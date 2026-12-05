"""Bounded evidence values; configuration is never a runtime observation."""

import math
from dataclasses import dataclass
from enum import StrEnum


class ComponentRole(StrEnum):
    TRANSCRIPTION = "transcription"
    DIARIZATION = "diarization"
    VOICE_IDENTIFICATION = "voice_identification"
    SUMMARIZATION = "summarization"

    @property
    def engine(self) -> str:
        return {
            self.TRANSCRIPTION: "Parakeet STT",
            self.DIARIZATION: "pyannote",
            self.VOICE_IDENTIFICATION: "WeSpeaker",
            self.SUMMARIZATION: "Qwen4 GGUF",
        }[self]


class ReadinessState(StrEnum):
    UNKNOWN = "unknown"
    ABSENT_DAEMON = "absent_daemon"
    MISSING_DEPENDENCY = "missing_dependency"
    STALE = "stale"
    ERROR = "error"
    TIMEOUT = "timeout"
    LOADING = "loading"
    LOADED = "loaded"

    @property
    def action(self) -> str:
        return {
            self.UNKNOWN: "Request an explicit runtime observation.",
            self.ABSENT_DAEMON: "Check the daemon separately, then refresh.",
            self.MISSING_DEPENDENCY: "Resolve the reported dependency separately.",
            self.STALE: "Refresh expired evidence.",
            self.ERROR: "Inspect the readiness service, then retry.",
            self.TIMEOUT: "Retry after the bounded probe has finished.",
            self.LOADING: "Refresh to observe completion; no load is requested here.",
            self.LOADED: "Refresh to verify this runtime observation is current.",
        }[self]


def bounded_text(value: str | None) -> None:
    """Reject oversized metadata rather than silently altering an identity."""
    if value is not None and (not isinstance(value, str) or len(value) > 512):
        raise ValueError("Metadata must be at most 512 characters")


@dataclass(frozen=True)
class Identity:
    model_id: str
    revision: str | None = None
    runtime: str | None = None
    location: str | None = None
    format: str | None = None
    quantization: str | None = None
    verified_size_bytes: int | None = None
    verified_license: str | None = None

    def __post_init__(self) -> None:
        for value in (
            self.model_id,
            self.revision,
            self.runtime,
            self.location,
            self.format,
            self.quantization,
            self.verified_license,
        ):
            bounded_text(value)
        if not self.model_id.strip():
            raise ValueError("Identity must be explicit")
        if self.verified_size_bytes is not None and not (
            0 <= self.verified_size_bytes <= 2**63 - 1
        ):
            raise ValueError("Invalid verified size")


@dataclass(frozen=True)
class Evidence:
    identity: Identity
    source: str
    observed_at: float

    def __post_init__(self) -> None:
        bounded_text(self.source)
        if not self.source.strip() or not math.isfinite(self.observed_at):
            raise ValueError("Evidence requires a source and finite timestamp")


@dataclass(frozen=True)
class Observation:
    role: ComponentRole
    state: ReadinessState
    observed_at: float
    source: str
    asset: Evidence | None = None
    runtime: Evidence | None = None
    dependency: str | None = None

    def __post_init__(self) -> None:
        bounded_text(self.source)
        bounded_text(self.dependency)
        if not self.source.strip() or not math.isfinite(self.observed_at):
            raise ValueError("Observation requires a source and finite timestamp")
        if self.state == ReadinessState.MISSING_DEPENDENCY and not self.dependency:
            raise ValueError("Missing dependency requires an explicit name")


@dataclass(frozen=True)
class ComponentRow:
    role: ComponentRole
    configured: Identity | None
    state: ReadinessState = ReadinessState.UNKNOWN
    observation: Observation | None = None

    @property
    def loaded_identity(self) -> Identity | None:
        """Only fresh, explicitly loaded runtime evidence establishes identity."""
        if (
            self.state == ReadinessState.LOADED
            and self.observation
            and self.observation.runtime
        ):
            return self.observation.runtime.identity
        return None

    @property
    def action(self) -> str:
        return self.state.action
