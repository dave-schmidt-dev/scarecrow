"""Explicit optional loopback service adapters: contract admission and discovery.

Scarecrow's embedded backend stays the default. A service connection exists only
when the owner configures one, binds only what the pinned compatibility contract
documents (``local-model-service-contract.md``, content digest below), and sends
no transcript, credential or file during discovery. If the contract bytes are
missing or differ from the pinned digest, every adapter is unavailable.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .endpoint_policy import (
    CancelToken,
    Endpoint,
    ServiceError,
    parse_endpoint,
    request,
)

CONTRACT_SHA256 = "caf47c57d2526dcf42905cc6acb48f06d2cc20ebdf578b0bb23713a293271f1d"
# Main places the accepted contract bytes here; absence fails closed.
CONTRACT_PATH = (
    Path(__file__).resolve().parents[2] / "docs" / "local-model-service-contract.md"
)
_DIGEST_PREFIX = b"content-sha256: "
MAX_MODELS = 256
PROBE_TIMEOUT = 5.0
PROBE_MAX_BYTES = 1024 * 1024


class ServiceAdapter(StrEnum):
    OLLAMA = "ollama"
    LM_STUDIO = "lmstudio"

    @property
    def default_port(self) -> int:
        return 11434 if self is ServiceAdapter.OLLAMA else 1234

    @property
    def unsupported(self) -> tuple[str, ...]:
        """Documented unsupported capabilities, surfaced to the owner."""
        common = ("credentials", "tools", "images", "embeddings", "model_import")
        if self is ServiceAdapter.OLLAMA:
            return (*common, "repeat_penalty", "output_budget_request", "think")
        return (*common, "stateful_chat", "reasoning_parameter", "integrations")


def admit_contract(path: Path | None = None, expected: str | None = None) -> str:
    """Return the verified digest or raise ``contract_unavailable`` (fail closed)."""
    path = CONTRACT_PATH if path is None else path
    expected = CONTRACT_SHA256 if expected is None else expected
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as stream:
            raw = stream.read(1024 * 1024 + 1)
    except OSError as exc:
        raise ServiceError("contract_unavailable", "contract file missing") from exc
    if len(raw) > 1024 * 1024:
        raise ServiceError("contract_unavailable", "contract file too large")
    cut = raw.rstrip(b"\n").rfind(b"\n") + 1
    body, last = raw[:cut], raw[cut:]
    if cut == 0 or not last.startswith(_DIGEST_PREFIX) or not last.endswith(b"\n"):
        raise ServiceError("contract_unavailable", "contract digest line missing")
    declared = last[len(_DIGEST_PREFIX) : -1].decode("ascii", "replace")
    actual = hashlib.sha256(body).hexdigest()
    if actual != declared or actual != expected:
        raise ServiceError("contract_unavailable", "contract digest mismatch")
    return actual


@dataclass(frozen=True)
class ServiceConnection:
    """An explicit owner-configured service identity (no credentials, ever)."""

    adapter: ServiceAdapter
    endpoint: Endpoint
    model: str = ""

    def to_payload(self) -> dict[str, object]:
        return {
            "adapter": self.adapter.value,
            "endpoint": self.endpoint.origin,
            "model": self.model,
        }


def parse_connection(
    value: object, *, require_model: bool = False
) -> ServiceConnection:
    """Validate a settings/command mapping; unknown fields are rejected."""
    if not isinstance(value, dict) or not {"adapter"} <= set(value) <= {
        "adapter",
        "endpoint",
        "model",
    }:
        raise ServiceError("invalid_connection", "unexpected connection fields")
    try:
        adapter = ServiceAdapter(value["adapter"])
    except ValueError as exc:
        raise ServiceError("invalid_connection", "unknown adapter") from exc
    raw = value.get("endpoint")
    endpoint = parse_endpoint(
        raw if raw else f"http://127.0.0.1:{adapter.default_port}",
        default_port=adapter.default_port,
    )
    model = value.get("model", "")
    if (
        not isinstance(model, str)
        or len(model) > 512
        or model != model.strip()
        or any(ord(c) < 32 for c in model)
        or (require_model and not model)
    ):
        raise ServiceError("invalid_connection", "invalid model identifier")
    return ServiceConnection(adapter, endpoint, model)


@dataclass(frozen=True)
class ServiceModel:
    """Truthful discovery values; ``None`` means the service did not say."""

    name: str
    loaded: bool | None = None
    context_length: int | None = None
    max_context_length: int | None = None
    parameter_size: str | None = None
    quantization: str | None = None
    format: str | None = None
    vision: bool | None = None
    tool_use: bool | None = None
    reasoning: bool | None = None


@dataclass(frozen=True)
class ServiceProbe:
    adapter: ServiceAdapter
    origin: str
    version: str | None
    models: tuple[ServiceModel, ...]
    truncated: bool
    contract_sha256: str

    def to_payload(self) -> dict[str, object]:
        return {
            "adapter": self.adapter.value,
            "origin": self.origin,
            "version": self.version,
            "truncated": self.truncated,
            "contract_sha256": self.contract_sha256,
            "unsupported": list(self.adapter.unsupported),
            "models": [m.__dict__ for m in self.models],
        }


def _json(raw: bytes) -> dict:
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ServiceError("malformed_response", "not JSON") from exc
    if not isinstance(value, dict):
        raise ServiceError("malformed_response", "not an object")
    return value


def _text(value: object, limit: int = 512) -> str | None:
    return value if isinstance(value, str) and 0 < len(value) <= limit else None


def _count(value: object) -> int | None:
    return value if type(value) is int and 0 < value <= 2**31 else None


def _flag(value: object) -> bool | None:
    return value if type(value) is bool else None


def _models(items: object) -> tuple[list[object], bool]:
    if not isinstance(items, list):
        raise ServiceError("malformed_response", "models is not a list")
    return items[:MAX_MODELS], len(items) > MAX_MODELS


def parse_ollama_probe(
    version: dict, tags: dict
) -> tuple[str, list[ServiceModel], bool]:
    """Bind only ``/api/version`` and ``/api/tags`` (contract 3.1)."""
    number = _text(version.get("version"), 64)
    if number is None:
        raise ServiceError("malformed_response", "version missing")
    items, truncated = _models(tags.get("models"))
    models = []
    for item in items:
        name = _text(item.get("name")) if isinstance(item, dict) else None
        if name is None:
            raise ServiceError("malformed_response", "model identity missing")
        details = item.get("details")
        details = details if isinstance(details, dict) else {}
        models.append(
            ServiceModel(
                name,
                parameter_size=_text(details.get("parameter_size"), 64),
                quantization=_text(details.get("quantization_level"), 64),
                format=_text(details.get("format"), 64),
            )
        )
    return number, models, truncated


def parse_lmstudio_models(listing: dict) -> tuple[list[ServiceModel], bool]:
    """Bind only ``GET /api/v1/models``; embedding entries are skipped (4.1)."""
    items, truncated = _models(listing.get("models"))
    models = []
    for item in items:
        if not isinstance(item, dict) or item.get("type") not in ("llm", "embedding"):
            raise ServiceError("malformed_response", "model entry malformed")
        if item["type"] != "llm":
            continue
        key = _text(item.get("key"))
        if key is None:
            raise ServiceError("malformed_response", "model identity missing")
        instances = item.get("loaded_instances")
        if not isinstance(instances, list):
            raise ServiceError("malformed_response", "loaded_instances missing")
        loaded_context = None
        for instance in instances:
            config = instance.get("config") if isinstance(instance, dict) else None
            if isinstance(config, dict) and _count(config.get("context_length")):
                loaded_context = config["context_length"]
                break
        quantization = item.get("quantization")
        capabilities = item.get("capabilities")
        capabilities = capabilities if isinstance(capabilities, dict) else {}
        models.append(
            ServiceModel(
                key,
                loaded=bool(instances),
                context_length=loaded_context,
                max_context_length=_count(item.get("max_context_length")),
                parameter_size=_text(item.get("params_string"), 64),
                quantization=_text(
                    quantization.get("name")
                    if isinstance(quantization, dict)
                    else None,
                    64,
                ),
                format=_text(item.get("format"), 64),
                vision=_flag(capabilities.get("vision")),
                tool_use=_flag(capabilities.get("trained_for_tool_use")),
                reasoning=_flag(capabilities.get("reasoning")),
            )
        )
    return models, truncated


def probe(
    connection: ServiceConnection,
    *,
    timeout: float = PROBE_TIMEOUT,
    cancel: CancelToken | None = None,
    contract_path: Path | None = None,
) -> ServiceProbe:
    """Explicit model-list probe. GET only: no transcript, body or credentials."""
    digest = admit_contract(contract_path)
    cancel = cancel or CancelToken()

    def get(path: str) -> dict:
        return _json(
            request(
                connection.endpoint,
                "GET",
                path,
                timeout=timeout,
                max_bytes=PROBE_MAX_BYTES,
                cancel=cancel,
            )
        )

    if connection.adapter is ServiceAdapter.OLLAMA:
        version, models, truncated = parse_ollama_probe(
            get("/api/version"), get("/api/tags")
        )
    else:
        # No version endpoint is documented; the v1 schema implies LM Studio >= 0.4.0.
        version = None
        models, truncated = parse_lmstudio_models(get("/api/v1/models"))
    return ServiceProbe(
        connection.adapter,
        connection.endpoint.origin,
        version,
        tuple(models),
        truncated,
        digest,
    )
