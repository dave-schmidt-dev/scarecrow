"""LLM backend implementations (GGUF and services) and their generation helpers."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from pathlib import Path

from scarecrow import config
from scarecrow.components.assets import (
    Asset,
    LoadReceipt,
    inspect_asset,
    inspect_gguf_metadata,
)
from scarecrow.components.gguf_metadata import QWEN4_ARCHITECTURES, GGUFMetadata
from scarecrow.components.settings_store import Selection

from . import gguf_discovery
from .events import bind_token_heuristics
from .footer import log
from .gguf_discovery import _MODEL_PATTERNS, _model_name_from_gguf
from .requests import journaled_completion
from .service_backends import ServiceBackend, create_service_backend


@dataclass(frozen=True)
class GenerationSettings:
    """Generation values copied at job admission, including retry sampling."""

    output_budget: int
    temperature: float = 0.3
    retry_temperature: float = 0.1
    repeat_penalty: float = 1.1
    top_k: int = 40
    top_p: float = 0.95
    chars_per_token: int = 4
    presence_penalty: float = 0.0
    min_p: float = 0.0

    def __post_init__(self):
        if type(self.output_budget) is not int or not 0 < self.output_budget <= 524288:
            raise ValueError("Invalid output budget")
        if (
            type(self.chars_per_token) is not int
            or not 0 < self.chars_per_token <= 1024
        ):
            raise ValueError("Invalid chars-per-token")
        import math

        for value in (
            self.temperature,
            self.retry_temperature,
            self.repeat_penalty,
            self.top_p,
            self.presence_penalty,
            self.min_p,
        ):
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError("Invalid sampling value")
        if (
            not 0 <= self.temperature <= 2
            or not 0 <= self.retry_temperature <= 2
            or not 0 < self.repeat_penalty <= 2
            or not 0 < self.top_p <= 1
            or not 0 <= self.presence_penalty <= 2
            or not 0 <= self.min_p <= 1
            or type(self.top_k) is not int
            or not 0 <= self.top_k <= 1000
        ):
            raise ValueError("Invalid sampling bounds")

    @classmethod
    def for_asset(
        cls,
        asset: Asset | GGUFMetadata | None,
        output_budget: int,
        *,
        chars_per_token: int = 4,
    ) -> GenerationSettings:
        """Select Qwen4 card settings while preserving legacy custom defaults."""
        architecture = (
            asset.metadata.architecture
            if isinstance(asset, Asset)
            else asset.architecture
            if isinstance(asset, GGUFMetadata)
            else None
        )
        if architecture in QWEN4_ARCHITECTURES:
            return cls(
                output_budget,
                temperature=0.7,
                retry_temperature=0.7,
                repeat_penalty=1.0,
                top_k=20,
                top_p=0.80,
                chars_per_token=chars_per_token,
                presence_penalty=1.5,
                min_p=0.0,
            )
        return cls(output_budget, chars_per_token=chars_per_token)


@dataclass(frozen=True)
class SummaryJob:
    """Immutable selection and generation identity for one processing job."""

    selection: Selection
    generation: GenerationSettings

    def to_payload(self) -> dict:
        """Return JSON-shaped job data, preserving tuple-backed shard storage."""
        payload = asdict(self)
        asset = payload["selection"].get("asset")
        if asset is not None:
            asset["shards"] = list(asset.get("shards", ()))
        return payload

    @classmethod
    def from_payload(cls, payload: dict) -> SummaryJob:
        """Restore only bounded persisted identities; validate content on worker."""
        import json

        if len(json.dumps(payload, allow_nan=False).encode()) > 65536:
            raise ValueError("Job snapshot exceeds capacity")
        if set(payload) != {"selection", "generation"}:
            raise ValueError("Invalid job snapshot")
        fields = dict(payload["selection"])
        asset = fields.get("asset")
        if asset is not None:
            asset = dict(asset)
            asset["metadata"] = GGUFMetadata(**asset["metadata"])
            asset["shards"] = tuple(asset.get("shards", ()))
            fields["asset"] = Asset(**asset)
        if fields.get("receipt") is not None:
            fields["receipt"] = LoadReceipt(**fields["receipt"])
        selection = Selection(**fields)
        if (
            type(selection.revision) is not int
            or not 0 <= selection.revision < 2**53
            or type(selection.invalidated) is not bool
            or selection.invalidated
            or selection.asset is None
        ):
            raise ValueError("Invalid job selection")
        asset = selection.asset
        if (
            not Path(asset.path).is_absolute()
            or len(asset.path.encode()) > 4096
            or type(asset.size) is not int
            or not 0 < asset.size <= 64 * 1024**3
            or len(asset.sha256) != 64
            or any(c not in "0123456789abcdef" for c in asset.sha256)
        ):
            raise ValueError("Invalid job asset")
        receipt = selection.receipt
        if receipt and (
            receipt.asset_sha256 != asset.sha256
            or not receipt.owner_id
            or not receipt.runtime
            or type(receipt.synthetic) is not bool
        ):
            raise ValueError("Invalid job receipt")
        return cls(selection, GenerationSettings(**payload["generation"]))


def validate_summary_job(job: SummaryJob, progress: Callable = lambda _: None) -> None:
    """Validate pinned content on the existing processing worker, before output."""
    asset = job.selection.asset
    if asset is None or job.selection.invalidated:
        raise ValueError("Pinned selection is unavailable")
    progress("Validating admitted asset identity")
    if inspect_asset(asset.path, progress=progress) != asset:
        raise ValueError("Admitted asset changed")


_summary_job: ContextVar[tuple | None] = ContextVar(
    "scarecrow_summary_job", default=None
)


@contextmanager
def bind_summary_job(
    job: SummaryJob | None, *, progress: Callable = lambda _: None, owner=None
):
    """Bind an existing owner on this worker without changing shared config."""
    token = _summary_job.set((job, progress, owner) if job is not None else None)
    try:
        values = (
            (job.generation.chars_per_token, job.generation.output_budget)
            if job is not None
            else None
        )
        with bind_token_heuristics(values):
            yield
    finally:
        _summary_job.reset(token)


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
    """Load the compatible local runtime for one GGUF architecture."""
    try:
        metadata = inspect_gguf_metadata(gguf_path)
    except (OSError, ValueError):
        metadata = None
    if metadata is not None and metadata.architecture in QWEN4_ARCHITECTURES:
        from .llama_server_backend import LlamaServerBackend

        backend = LlamaServerBackend(gguf_path, ctx_size)
        backend.load()
        return backend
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
    generation: GenerationSettings | None = None,
) -> tuple[str, int]:
    """Generate a chat completion. Loads model if *llm* is not provided.

    Returns (generated_text, total_tokens).
    """
    generation = generation or GenerationSettings(config.SUMMARIZER_OUTPUT_BUDGET)
    owns_llm = llm is None
    if owns_llm:
        llm = _load_model(gguf_path, ctx_size)
    try:
        completion = dict(
            asset_path=gguf_path,
            ctx_size=ctx_size,
            max_tokens=generation.output_budget,
            repeat_penalty=generation.repeat_penalty,
            top_k=generation.top_k,
            top_p=generation.top_p,
        )
        if generation.presence_penalty:
            completion["presence_penalty"] = generation.presence_penalty
        if generation.min_p:
            completion["min_p"] = generation.min_p
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]
        # Chat completion — works for all models via embedded chat template.
        response = journaled_completion(
            llm,
            messages=messages,
            temperature=generation.temperature,
            **completion,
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
        response2 = journaled_completion(
            llm,
            messages=[*messages, {"role": "assistant", "content": prefix}],
            temperature=generation.retry_temperature,
            **completion,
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
            close = getattr(llm, "close", None)
            if callable(close):
                close()
            del llm


class _GgufBackend:
    """GGUF-based summarizer backend using llama-cpp-python."""

    def __init__(
        self,
        gguf_path: Path,
        ctx_size: int,
        generation: GenerationSettings | None = None,
    ) -> None:
        self._generation = generation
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
        if self._generation is None:
            try:
                metadata = inspect_gguf_metadata(self._gguf_path)
            except (OSError, ValueError):
                metadata = None
            self._generation = GenerationSettings.for_asset(
                metadata,
                config.SUMMARIZER_OUTPUT_BUDGET,
                chars_per_token=config.SUMMARIZER_CHARS_PER_TOKEN,
            )
        self._llm = _load_model(self._gguf_path, self._ctx_size)

    def generate(self, system_prompt: str, user_content: str) -> tuple[str, int]:
        return _generate(
            self._gguf_path,
            system_prompt,
            user_content,
            self._ctx_size,
            llm=self._llm,
            generation=self._generation,
        )

    def prepare_json(self, schema):
        """Check the selected grammar before any completion is requested."""
        from .llama_server_backend import LlamaServerBackend

        if isinstance(self._llm, LlamaServerBackend):
            return self._llm.validate_json_schema(schema)
        from scarecrow.rich_transcript.production import check_grammar

        try:
            check_grammar(self._llm, schema)
        except ValueError:
            return False
        return True

    def complete_json(
        self, system_prompt: str, user_content: str, schema: dict, max_tokens: int
    ) -> str:
        """Return raw grammar-constrained JSON; Markdown cleanup would erase it."""
        generation = self._generation or GenerationSettings(
            config.SUMMARIZER_OUTPUT_BUDGET
        )
        from .requests import current_request_binding

        binding = current_request_binding()
        if binding and binding["identity"].get("citation_contract"):
            from scarecrow.rich_transcript.production import check_grammar

            check_grammar(self._llm, schema)
        response = journaled_completion(
            self._llm,
            asset_path=self._gguf_path,
            ctx_size=self._ctx_size,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            response_format={"type": "json_object", "schema": schema},
            max_tokens=min(max_tokens, generation.output_budget),
            temperature=generation.temperature,
            repeat_penalty=generation.repeat_penalty,
            top_k=generation.top_k,
            top_p=generation.top_p,
            **(
                {"presence_penalty": generation.presence_penalty}
                if generation.presence_penalty
                else {}
            ),
            **({"min_p": generation.min_p} if generation.min_p else {}),
        )
        choice = response["choices"][0]
        if choice.get("finish_reason") == "length":
            raise ValueError("archive_output_truncated")
        return choice["message"]["content"]

    def close(self) -> None:
        if self._llm is not None:
            close = getattr(self._llm, "close", None)
            if callable(close):
                close()
            del self._llm
            self._llm = None


# ---------------------------------------------------------------------------
# Reasoning-only placeholder
# ---------------------------------------------------------------------------

# Returned when a reply held only reasoning. Legacy producers write it into the
# summary file they create; immutable generation rejects it as empty_generation.
_REASONING_ONLY_PLACEHOLDER = (
    "## Summary\n\n"
    "*Auto-summarization produced only reasoning with no structured output. "
    "Re-run with `scripts/resummarize.py` to retry.*\n"
)


def current_summary_binding():
    """Return the calling worker's explicit frozen job and existing owner."""
    return _summary_job.get()


# ---------------------------------------------------------------------------
# Backend factory
# ---------------------------------------------------------------------------


def _create_backend(
    backend_name: str | None = None,
    *,
    model: str | None = None,
    ctx_size: int | None = None,
    job: SummaryJob | None = None,
    progress: Callable = lambda _: None,
    owner=None,
) -> _GgufBackend | ServiceBackend:
    """Create a summarizer backend.

    Args:
        backend_name: ``"gguf"``, ``"ollama"`` or ``"lmstudio"``. Defaults to
            the config value; the removed ``"mlx"`` reads as ``"gguf"``.
        model: Key from ``_MODEL_PATTERNS`` (GGUF only).
        ctx_size: Context window size (GGUF only).

    Raises:
        ValueError: If backend/model combination is invalid.
        FileNotFoundError: If GGUF model not found in HuggingFace cache.
    """
    bound = _summary_job.get()
    if job is None and bound is not None:
        job, progress, owner = bound
    if job is not None:
        if backend_name not in (None, "gguf") or model is not None:
            raise ValueError("Pinned jobs cannot override backend/model")
        asset = job.selection.asset
        if asset is None or job.selection.invalidated:
            raise ValueError("Pinned selection is unavailable")
        if type(ctx_size) is not int or not 0 < ctx_size <= 524288:
            raise ValueError("Invalid context size")
        validate_summary_job(job, progress)
        # A synthetic owner is injected only by qualification fixtures. The
        # canonical pipeline still owns load/generate/close and their lifetime.
        factory = getattr(owner, "create_backend", None)
        if callable(factory):
            return factory(job, ctx_size)
        return _GgufBackend(Path(asset.path), ctx_size, job.generation)
    backend_name = backend_name or config.SUMMARIZER_BACKEND
    if backend_name in ("ollama", "lmstudio"):
        # Explicit opt-in only; the configured default never selects a service.
        if model is not None:
            raise ValueError("Service backends use the configured service model")
        return create_service_backend(backend_name, ctx_size=ctx_size)

    if backend_name == "mlx":
        log.warning("The removed 'mlx' summarizer backend was requested; using gguf")
    elif backend_name != "gguf":
        raise ValueError(f"Unknown summarizer backend: {backend_name!r}")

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
            std_path = f"{std_root}/qwen4-35b/{config.SUMMARIZER_GGUF_STD_FILENAME}"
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
