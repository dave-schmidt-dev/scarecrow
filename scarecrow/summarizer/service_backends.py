"""Summarizer backends over optional loopback Ollama / LM Studio services.

Binds only the native APIs documented in the pinned compatibility contract.
Non-streaming completion; cancellation closes the connection (servers may keep
generating: the contract documents no server-side cancel). Every generation
attempt freezes an immutable request snapshot before any byte is sent, and no
failure falls back to another backend or endpoint.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from pathlib import Path

from scarecrow import config
from scarecrow.components import connections
from scarecrow.components.connections import (
    ServiceAdapter,
    ServiceConnection,
    parse_connection,
)
from scarecrow.components.endpoint_policy import CancelToken, ServiceError, request
from scarecrow.components.settings_store import default_settings_store

DEFAULT_GENERATION_TIMEOUT = 900.0
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_OUTPUT_CHARS = 2 * 1024 * 1024


@dataclass(frozen=True)
class ServiceRequestSnapshot:
    """Frozen request identity for one attempt; ``body`` is memory-only."""

    attempt: int
    adapter: str
    origin: str
    path: str
    model: str
    context_length: int
    temperature: float
    body_sha256: str
    contract_sha256: str
    unsupported_settings: tuple[str, ...]
    body: bytes = field(repr=False, compare=False)


def _bounded_int(value: object) -> int:
    return value if type(value) is int and 0 <= value <= 2**40 else 0


def _build_ollama(model, system, user, ctx, gen, temperature) -> bytes:
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "stream": False,
        "options": {
            "num_ctx": ctx,
            "temperature": temperature,
            "top_k": gen.top_k,
            "top_p": gen.top_p,
        },
    }
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()


def _build_lmstudio(model, system, user, ctx, gen, temperature) -> bytes:
    body = {
        "model": model,
        "system_prompt": system,
        "input": user,
        "stream": False,
        "store": False,
        "temperature": temperature,
        "top_p": gen.top_p,
        "top_k": gen.top_k,
        "repeat_penalty": gen.repeat_penalty,
        "context_length": ctx,
        "max_output_tokens": gen.output_budget,
    }
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()


class ServiceBackend:
    """Same ``load/generate/close`` surface as the embedded backends."""

    def __init__(
        self,
        connection: ServiceConnection,
        ctx_size: int,
        generation=None,
        *,
        timeout: float = DEFAULT_GENERATION_TIMEOUT,
        contract_path: Path | None = None,
    ) -> None:
        from .backends import GenerationSettings

        if not connection.model:
            raise ServiceError("invalid_connection", "model is required")
        if type(ctx_size) is not int or not 0 < ctx_size <= 524288:
            raise ServiceError("context_unsupported", "invalid context size")
        if not math.isfinite(timeout) or not 0 < timeout <= 3600:
            raise ServiceError("invalid_request", "timeout")
        self.connection = connection
        self._generation = generation or GenerationSettings(
            config.SUMMARIZER_OUTPUT_BUDGET
        )
        self._requested_ctx = ctx_size
        self._ctx = ctx_size
        self._timeout = timeout
        self._contract_path = contract_path
        self._contract = ""
        self._cancel = CancelToken()
        self._attempts: list[ServiceRequestSnapshot] = []
        self._loaded = False

    @property
    def name(self) -> str:
        return self.connection.model

    @property
    def footer_info(self) -> str:
        return f"{self.connection.adapter.value} ctx {self._ctx}"

    @property
    def attempts(self) -> tuple[ServiceRequestSnapshot, ...]:
        return tuple(self._attempts)

    @property
    def unsupported_settings(self) -> tuple[str, ...]:
        if self.connection.adapter is ServiceAdapter.OLLAMA:
            return ("repeat_penalty", "output_budget_request")
        return ()

    def cancel(self) -> None:
        """Abort an in-flight attempt; later generate calls are refused."""
        self._cancel.cancel()

    def load(self) -> None:
        """Explicit admission: contract, reachability, model, and context bounds."""
        self._contract = connections.admit_contract(self._contract_path)
        found = connections.probe(
            self.connection,
            timeout=min(connections.PROBE_TIMEOUT, self._timeout),
            cancel=self._cancel,
            contract_path=self._contract_path,
        )
        match = next((m for m in found.models if m.name == self.connection.model), None)
        if match is None:
            raise ServiceError("model_unavailable", "model not offered by service")
        if self.connection.adapter is ServiceAdapter.LM_STUDIO:
            # Prefer the loaded instance's context; never exceed the model maximum.
            self._ctx = match.context_length or self._requested_ctx
            if match.max_context_length is None or self._ctx > match.max_context_length:
                raise ServiceError("context_unsupported", "exceeds service maximum")
        self._loaded = True

    def _snapshot(self, attempt: int, system: str, user: str, temperature: float):
        gen = self._generation
        build = (
            _build_ollama
            if self.connection.adapter is ServiceAdapter.OLLAMA
            else _build_lmstudio
        )
        raw = build(self.connection.model, system, user, self._ctx, gen, temperature)
        path = (
            "/api/chat"
            if self.connection.adapter is ServiceAdapter.OLLAMA
            else "/api/v1/chat"
        )
        snapshot = ServiceRequestSnapshot(
            attempt,
            self.connection.adapter.value,
            self.connection.endpoint.origin,
            path,
            self.connection.model,
            self._ctx,
            temperature,
            hashlib.sha256(raw).hexdigest(),
            self._contract,
            self.unsupported_settings,
            raw,
        )
        self._attempts.append(snapshot)
        return snapshot

    def _complete(self, snapshot: ServiceRequestSnapshot) -> tuple[str, int, int]:
        """Send one frozen snapshot; return ``(text, prompt_tokens, total_tokens)``."""
        raw = request(
            self.connection.endpoint,
            "POST",
            snapshot.path,
            snapshot.body,
            timeout=self._timeout,
            max_bytes=MAX_RESPONSE_BYTES,
            cancel=self._cancel,
        )
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError) as exc:
            raise ServiceError("malformed_response", "not JSON") from exc
        if not isinstance(data, dict):
            raise ServiceError("malformed_response", "not an object")
        if self.connection.adapter is ServiceAdapter.OLLAMA:
            return self._parse_ollama(data)
        return self._parse_lmstudio(data)

    def _parse_ollama(self, data: dict) -> tuple[str, int, int]:
        if "error" in data:
            raise ServiceError("service_error", "service reported an error")
        message = data.get("message")
        if (
            data.get("done") is not True
            or not isinstance(message, dict)
            or not isinstance(message.get("content"), str)
        ):
            raise ServiceError("malformed_response", "incomplete chat response")
        text = message["content"]
        if len(text) > MAX_OUTPUT_CHARS:
            raise ServiceError("response_too_large", "output too long")
        prompt, produced = (
            _bounded_int(data.get("prompt_eval_count")),
            _bounded_int(data.get("eval_count")),
        )
        # Overflow behavior is undocumented: a full context means possible truncation.
        if prompt >= self._ctx:
            raise ServiceError("context_exceeded", "prompt filled the context")
        if produced > self._generation.output_budget:
            raise ServiceError("output_budget_exceeded", "service ignored the budget")
        if data.get("done_reason") == "length":
            raise ServiceError("truncated_output", "reply stopped at a length limit")
        return text, prompt, prompt + produced

    def _parse_lmstudio(self, data: dict) -> tuple[str, int, int]:
        if "error" in data:
            raise ServiceError("service_error", "service reported an error")
        output = data.get("output")
        if not isinstance(output, list):
            raise ServiceError("malformed_response", "output missing")
        parts = []
        for item in output:
            kind = item.get("type") if isinstance(item, dict) else None
            if kind == "message" and isinstance(item.get("content"), str):
                parts.append(item["content"])
            elif kind in ("tool_call", "invalid_tool_call"):
                raise ServiceError("unsupported_response", "tool calls are unsupported")
            elif kind not in ("reasoning", "message"):
                raise ServiceError("malformed_response", "unknown output item")
        text = "".join(parts)
        if len(text) > MAX_OUTPUT_CHARS:
            raise ServiceError("response_too_large", "output too long")
        stats = data.get("stats")
        stats = stats if isinstance(stats, dict) else {}
        prompt = _bounded_int(stats.get("input_tokens"))
        produced = _bounded_int(stats.get("total_output_tokens"))
        # LM Studio reports no stop reason; a reply that used the whole
        # ``max_output_tokens`` budget is treated as cut off.
        if produced >= self._generation.output_budget:
            raise ServiceError("truncated_output", "reply used the whole budget")
        return text, prompt, prompt + produced

    def generate(self, system_prompt: str, user_content: str) -> tuple[str, int]:
        """Generate with one deterministic retry; return ``(text, total_tokens)``."""
        from .backends import _REASONING_ONLY_PLACEHOLDER, _strip_reasoning
        from .events import _estimate_tokens

        if not self._loaded:
            raise ServiceError("not_loaded", "load() must succeed first")
        needed = _estimate_tokens(system_prompt + user_content)
        if needed + self._generation.output_budget > self._ctx:
            raise ServiceError("context_exceeded", "prompt and budget exceed context")
        total = 0
        for attempt, temperature in enumerate(
            (self._generation.temperature, self._generation.retry_temperature), 1
        ):
            snapshot = self._snapshot(attempt, system_prompt, user_content, temperature)
            raw_text, _, total = self._complete(snapshot)
            text = _strip_reasoning(raw_text)
            if text:
                return text, total
        return _REASONING_ONLY_PLACEHOLDER, total

    def close(self) -> None:
        self._cancel.cancel()
        self._loaded = False


def _saved_connection(adapter: str, settings) -> ServiceConnection | None:
    """Return the owner-saved connection for ``adapter``, if one exists."""
    _revision, saved = (settings or default_settings_store()).connection_snapshot()
    if saved is None or saved.get("adapter") != adapter:
        return None
    return parse_connection(saved, require_model=True)


def create_service_backend(
    adapter: str,
    *,
    ctx_size: int | None,
    connection: ServiceConnection | None = None,
    generation=None,
    timeout: float = DEFAULT_GENERATION_TIMEOUT,
    contract_path: Path | None = None,
    settings=None,
) -> ServiceBackend:
    """Explicit factory: saved connection, else configured endpoint/model.

    A saved connection for ``adapter`` is re-admitted by endpoint policy and
    wins over env; a rejected one raises rather than falling back to env.
    """
    if connection is None:
        connection = _saved_connection(adapter, settings)
    if connection is None:
        connection = parse_connection(
            {
                "adapter": adapter,
                "endpoint": config.SUMMARIZER_SERVICE_ENDPOINT,
                "model": config.SUMMARIZER_SERVICE_MODEL,
            },
            require_model=True,
        )
    if connection.adapter.value != adapter:
        raise ServiceError("invalid_connection", "adapter mismatch")
    if ctx_size is None:
        raise ServiceError("context_unsupported", "ctx_size is required")
    return ServiceBackend(
        connection,
        ctx_size,
        generation,
        timeout=timeout,
        contract_path=contract_path,
    )
