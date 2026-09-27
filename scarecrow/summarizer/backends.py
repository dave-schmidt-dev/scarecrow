"""LLM backend implementations (gguf/mlx) and their generation helpers."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from scarecrow import config

from . import gguf_discovery
from .events import _estimate_tokens
from .footer import log
from .gguf_discovery import _MODEL_PATTERNS, _model_name_from_gguf

# ---------------------------------------------------------------------------
# Output cleanup
# ---------------------------------------------------------------------------


def _strip_reasoning(text: str) -> str:
    """Remove chain-of-thought reasoning from model output.

    Some models wrap reasoning in <think>...</think> tags, or emit
    free-form reasoning before the actual structured summary.  We try
    several strategies in order:
      1. Strip <think>…</think> blocks (may appear at the start).
      2. Keep only text from the first ## heading onward.
      3. If neither works, the model produced only reasoning — return
         an error placeholder so the user knows to re-run.
    """
    import re

    # 1. Strip <think>…</think> blocks (greedy within each block).
    stripped = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
    if stripped:
        text = stripped

    # 2. Keep from first ## heading onward.
    heading_match = re.search(r"(?m)^## ", text)
    if heading_match:
        return text[heading_match.start() :]

    # 3. No heading found — model produced only reasoning.
    log.warning("Summarizer output contained no ## headings; treating as failed")
    return ""


def _redacted_digest(text: str) -> str:
    """Non-reversible stand-in for *text* safe to write to debug.log.

    Raw model output may contain transcript/summary content (potentially
    sensitive). Logging it verbatim — even truncated — leaks that content
    into a file that persists on disk. Callers should log this instead of
    the text itself; the length + short hash are enough to correlate log
    lines across a run without reconstructing the content.
    """
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
    return f"len={len(text)} sha256={digest}"


# ---------------------------------------------------------------------------
# GGUF backend (llama-cpp-python)
# ---------------------------------------------------------------------------


def _load_model(gguf_path: Path, ctx_size: int):
    """Load a Llama model. Caller owns the returned object's lifetime."""
    from llama_cpp import Llama

    return Llama(
        model_path=str(gguf_path),
        n_ctx=ctx_size,
        n_gpu_layers=-1,
        flash_attn=True,
        verbose=False,
    )


def _generate(
    gguf_path: Path,
    system_prompt: str,
    user_content: str,
    ctx_size: int,
    *,
    llm=None,
) -> tuple[str, int]:
    """Generate a chat completion. Loads model if *llm* is not provided.

    Returns (generated_text, total_tokens).
    """
    owns_llm = llm is None
    if owns_llm:
        llm = _load_model(gguf_path, ctx_size)
    try:
        # Chat completion — works for all models via embedded chat template.
        response = llm.create_chat_completion(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            max_tokens=config.SUMMARIZER_OUTPUT_BUDGET,
            temperature=0.3,
            repeat_penalty=1.1,
            top_k=40,
            top_p=0.95,
        )
        raw_text = response["choices"][0]["message"]["content"]
        log.debug("Raw model output: %s", _redacted_digest(raw_text))
        text = _strip_reasoning(raw_text)
        usage = response.get("usage", {})
        total_tokens = usage.get("total_tokens", 0)

        if text:
            return text, total_tokens

        # Model produced only reasoning / meta-commentary.  Retry with
        # a second chat completion that includes the forced prefix as an
        # assistant message start.  This is model-agnostic (the GGUF
        # chat template handles token wrapping).
        log.warning("Chat completion produced no summary; retrying with forced prefix")
        prefix = "## Summary\n\n"
        response2 = llm.create_chat_completion(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
                {"role": "assistant", "content": prefix},
            ],
            max_tokens=config.SUMMARIZER_OUTPUT_BUDGET,
            temperature=0.1,
            repeat_penalty=1.1,
            top_k=40,
            top_p=0.95,
        )
        raw_text2 = response2["choices"][0]["message"]["content"]
        log.debug("Retry raw output: %s", _redacted_digest(raw_text2))
        text = _strip_reasoning(prefix + raw_text2)
        usage2 = response2.get("usage", {})
        total_tokens = usage2.get("total_tokens", total_tokens)
        if text:
            return text, total_tokens

        # Both attempts failed — return error placeholder.
        return _REASONING_ONLY_PLACEHOLDER, total_tokens
    finally:
        if owns_llm:
            del llm


class _GgufBackend:
    """GGUF-based summarizer backend using llama-cpp-python."""

    def __init__(self, gguf_path: Path, ctx_size: int) -> None:
        self._gguf_path = gguf_path
        self._ctx_size = ctx_size
        self._llm = None

    @property
    def name(self) -> str:
        return _model_name_from_gguf(self._gguf_path)

    @property
    def footer_info(self) -> str:
        return f"ctx {self._ctx_size}"

    def load(self) -> None:
        self._llm = _load_model(self._gguf_path, self._ctx_size)

    def generate(self, system_prompt: str, user_content: str) -> tuple[str, int]:
        return _generate(
            self._gguf_path,
            system_prompt,
            user_content,
            self._ctx_size,
            llm=self._llm,
        )

    def close(self) -> None:
        if self._llm is not None:
            del self._llm
            self._llm = None


# ---------------------------------------------------------------------------
# MLX backend (mlx-vlm)
# ---------------------------------------------------------------------------


class _MlxBackend:
    """MLX-based summarizer backend using mlx-vlm for Apple Silicon."""

    def __init__(self, model_id: str, kv_bits: float | None = None) -> None:
        self._model_id = model_id
        self._kv_bits = kv_bits
        self._model = None
        self._processor = None

    @property
    def name(self) -> str:
        return self._model_id.split("/")[-1]

    @property
    def footer_info(self) -> str:
        if self._kv_bits is not None:
            return f"mlx · kv_bits {self._kv_bits}"
        return "mlx"

    def load(self) -> None:
        try:
            from mlx_vlm import load
        except ImportError as e:
            raise ImportError(
                "mlx-vlm is required for the MLX summarizer backend. "
                "Install with: uv sync"
            ) from e

        # Temporarily allow HF Hub network access — runtime.py sets
        # HF_HUB_OFFLINE=1 at startup to prevent implicit downloads
        # during recording.  The summarizer runs post-exit so this is safe.
        old_offline = os.environ.pop("HF_HUB_OFFLINE", None)
        try:
            log.info(
                "Loading MLX model %s (kv_bits=%s)...",
                self._model_id,
                self._kv_bits,
            )
            self._model, self._processor = load(self._model_id)
        finally:
            if old_offline is not None:
                os.environ["HF_HUB_OFFLINE"] = old_offline

    def generate(self, system_prompt: str, user_content: str) -> tuple[str, int]:
        try:
            from mlx_vlm import generate as mlx_generate
            from mlx_vlm.prompt_utils import apply_chat_template
        except ImportError as e:
            raise ImportError(
                "mlx-vlm is required for the MLX summarizer backend. "
                "Install with: uv sync"
            ) from e

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]
        formatted_prompt = apply_chat_template(
            self._processor,
            self._model.config,
            messages,
            num_images=0,
            add_generation_prompt=True,
        )
        kv_kwargs = {}
        if self._kv_bits is not None:
            kv_kwargs["kv_bits"] = self._kv_bits
            kv_kwargs["kv_quant_scheme"] = "turboquant"
        result = mlx_generate(
            self._model,
            self._processor,
            formatted_prompt,
            max_tokens=config.SUMMARIZER_OUTPUT_BUDGET,
            temperature=0.3,
            repetition_penalty=1.1,
            top_p=0.95,
            verbose=False,
            **kv_kwargs,
        )

        raw_text = result.text
        total_tokens = getattr(result, "total_tokens", 0) or (
            getattr(result, "prompt_tokens", 0)
            + getattr(result, "generation_tokens", 0)
        )
        if not total_tokens:
            total_tokens = _estimate_tokens(system_prompt + user_content + raw_text)

        log.debug("MLX raw output: %s", _redacted_digest(raw_text))
        text = _strip_reasoning(raw_text)
        if text:
            return text, total_tokens

        # Retry with forced prefix — include assistant start in messages.
        log.warning("MLX completion produced no summary; retrying with forced prefix")
        prefix = "## Summary\n\n"
        messages_retry = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
            {"role": "assistant", "content": prefix},
        ]
        formatted_retry = apply_chat_template(
            self._processor,
            self._model.config,
            messages_retry,
            num_images=0,
        )
        result2 = mlx_generate(
            self._model,
            self._processor,
            formatted_retry,
            max_tokens=config.SUMMARIZER_OUTPUT_BUDGET,
            temperature=0.1,
            repetition_penalty=1.1,
            top_p=0.95,
            verbose=False,
            **kv_kwargs,
        )
        raw_text2 = result2.text
        text = _strip_reasoning(prefix + raw_text2)
        if text:
            return text, total_tokens

        return _REASONING_ONLY_PLACEHOLDER, total_tokens

    def close(self) -> None:
        if self._model is not None:
            del self._model
            self._model = None
        if self._processor is not None:
            del self._processor
            self._processor = None


# ---------------------------------------------------------------------------
# Error summary
# ---------------------------------------------------------------------------

_REASONING_ONLY_PLACEHOLDER = (
    "## Summary\n\n"
    "*Auto-summarization produced only reasoning with no structured output. "
    "Re-run with `scripts/resummarize.py` to retry.*\n"
)


def _write_error_summary(
    session_dir: Path, error_msg: str, output_name: str = "summary.md"
) -> Path:
    summary_path = session_dir / output_name
    content = (
        f"# Summary (failed)\n\n"
        f"Auto-summarization failed: {error_msg}\n\n"
        f"To retry:\n\n"
        f"```\n"
        f"python3 scripts/resummarize.py {session_dir}\n"
        f"```\n"
    )
    summary_path.write_text(content, encoding="utf-8")
    return summary_path


# ---------------------------------------------------------------------------
# Backend factory
# ---------------------------------------------------------------------------


def _create_backend(
    backend_name: str | None = None,
    *,
    model: str | None = None,
    ctx_size: int | None = None,
) -> _GgufBackend | _MlxBackend:
    """Create a summarizer backend.

    Args:
        backend_name: ``"gguf"`` or ``"mlx"``.  Defaults to config value.
        model: Key from ``_MODEL_PATTERNS`` (GGUF only).
        ctx_size: Context window size (GGUF only).

    Raises:
        ValueError: If backend/model combination is invalid.
        FileNotFoundError: If GGUF model not found in HuggingFace cache.
    """
    backend_name = backend_name or config.SUMMARIZER_BACKEND

    if backend_name == "mlx":
        log.warning(
            "The 'mlx' summarizer backend is DEPRECATED and UNSUPPORTED. It is "
            "superseded by the llama.cpp standardization, and mlx-vlm 0.6.4 fails "
            "to load the Gemma family (audio_tower weight-shape mismatch / gemma3n "
            "loader bug). Use the default 'gguf' backend; see "
            "config.SUMMARIZER_BACKEND."
        )
        return _MlxBackend(
            config.SUMMARIZER_MLX_MODEL_ID,
            config.SUMMARIZER_MLX_KV_BITS,
        )

    # GGUF backend
    model_pattern = _MODEL_PATTERNS.get(model) if model else None
    gguf = gguf_discovery._discover_gguf(model_pattern=model_pattern)
    if gguf is None:
        model_label = model or "default"
        if model_pattern is None:
            # Default/production path: _discover_gguf searched all three tiers
            # (see its docstring) — name all three so the message matches what
            # actually ran, not just the legacy HF-cache glob.
            std_root = os.path.expanduser(
                os.environ.get("LOCAL_MODELS_DIR") or "~/models"
            )
            std_path = (
                f"{std_root}/gemma-4-repaired/{config.SUMMARIZER_GGUF_STD_FILENAME}"
            )
            raise FileNotFoundError(
                f"No GGUF model found for '{model_label}'. Searched, in order:\n"
                f"  1. configured repo+file: {config.SUMMARIZER_GGUF_REPO_ID}/"
                f"{config.SUMMARIZER_GGUF_FILENAME} (not resolvable from the "
                f"local HF cache)\n"
                f"  2. standard local-models dir: {std_path} (file not present; "
                f"root overridable via LOCAL_MODELS_DIR)\n"
                f"  3. legacy HF-cache glob: ~/.cache/huggingface/hub/ matching "
                f"'{config.SUMMARIZER_MODEL_PATTERN}' (no match)\n"
                f"Fix: drop the repaired .gguf at the standard-dir path above, "
                f"or override SCARECROW_SUMMARIZER_GGUF_STD_FILENAME / "
                f"SCARECROW_SUMMARIZER_GGUF_REPO_ID / "
                f"SCARECROW_SUMMARIZER_GGUF_FILENAME (or LOCAL_MODELS_DIR) to "
                f"point at where the model actually lives."
            )
        # Benchmark path: _discover_gguf skips tiers 1-2 entirely when
        # model_pattern is set, so only report the tier that actually ran.
        raise FileNotFoundError(
            f"No GGUF model found for benchmark model '{model_label}'. "
            f"Searched ~/.cache/huggingface/hub/ for a repo matching "
            f"'{model_pattern}' — no match. Check the download, or verify the "
            f"pattern in _MODEL_PATTERNS for '{model_label}'."
        )
    if ctx_size is None:
        raise ValueError("ctx_size is required for GGUF backend")
    return _GgufBackend(gguf, ctx_size)
