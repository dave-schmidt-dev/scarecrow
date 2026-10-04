"""Connection-owned synthetic PCM transport; production spans remain unavailable."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import threading
import time
import uuid
from concurrent.futures import Future
from dataclasses import asdict, dataclass, field
from pathlib import Path

from scarecrow.capture_executor import RuntimeCommandError
from scarecrow.capture_lifecycle import (
    OperationHandle,
    OperationKind,
    OperationOutcome,
    OperationState,
    OperationToken,
)
from scarecrow.recording_document import DocumentConflictError, DocumentValidationError
from scarecrow.runtime_protocol import CommandName, RuntimeErrorCode, RuntimeResponse
from scarecrow.voice_clip_transport import PageError, PCMPageProducer
from scarecrow.voice_excerpt_audio import PCMError, decode_source_span, require_integer


def _digest(value) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _sha(value) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(c in "0123456789abcdef" for c in value)
    )


@dataclass(frozen=True)
class SyntheticSourceSpan:
    """Explicit test-only artifact/span provenance returned by a trusted fixture.

    Wire payloads cannot construct providers or select filesystem paths.
    Task 5.1 must separately qualify a production source/clock/span resolver.
    """

    path: Path
    artifact_sha256: str
    start_frame: int
    frame_count: int


@dataclass
class _ClipTicket:
    request_id: str
    generation: int
    deadline: float
    intent: dict
    cancelled: threading.Event = field(default_factory=threading.Event)
    failure: RuntimeErrorCode = RuntimeErrorCode.STALE
    on_cancel: object = None


class VoiceClipOwner:
    """One bounded clip, including pending decode, owned by one connection."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._identity = uuid.uuid4().hex
        self._lock = threading.RLock()
        self._generation = 0
        self._ticket = None
        self._producer = None
        self._timer = None
        self._closed = False

    def _clear(self, failure=RuntimeErrorCode.STALE):
        if self._ticket is not None:
            self._ticket.failure = failure
            self._ticket.cancelled.set()
            if self._ticket.on_cancel is not None:
                self._ticket.on_cancel()
        self._ticket = self._producer = None
        self._generation += 1
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _expire(self, generation):
        with self._lock:
            if self._ticket is not None and self._ticket.generation == generation:
                self._clear(RuntimeErrorCode.TIMEOUT)

    def begin(self, command, deadline=None):
        """Reserve before executor submission so pending Opens are already busy."""
        payload = command.payload
        required = {
            "recording_id",
            "entry_id",
            "expected_revision",
            "expected_source_sha256",
            "snapshot_digest",
        }
        if set(payload) != required:
            raise PCMError(
                "open requires exactly recording, entry, revision, "
                "source and snapshot guards"
            )
        for key in ("recording_id", "entry_id"):
            if (
                not isinstance(payload[key], str)
                or not payload[key]
                or len(payload[key].encode()) > 128
            ):
                raise PCMError("invalid bounded recording/entry identity")
        require_integer(payload["expected_revision"], "expected_revision")
        if not _sha(payload["expected_source_sha256"]) or not _sha(
            payload["snapshot_digest"]
        ):
            raise PCMError("source and snapshot digests must be SHA256")
        if deadline is not None and (
            type(deadline) not in (int, float)
            or not math.isfinite(deadline)
            or deadline <= 0
        ):
            raise PCMError("deadline must be finite and positive")
        with self._lock:
            if self._closed:
                raise RuntimeCommandError(
                    RuntimeErrorCode.SHUTTING_DOWN, "clip owner closed"
                )
            if self._ticket is not None and self._clock() >= self._ticket.deadline:
                self._clear(RuntimeErrorCode.TIMEOUT)
            if self._ticket is not None:
                raise RuntimeCommandError(
                    RuntimeErrorCode.BUSY, "one clip request is already active"
                )
            self._generation += 1
            ticket = _ClipTicket(
                command.request_id,
                self._generation,
                self._clock() + min(30.0, deadline or 30.0),
                dict(payload),
            )
            self._ticket = ticket
            self._timer = threading.Timer(
                min(30.0, deadline or 30.0), self._expire, (ticket.generation,)
            )
            self._timer.daemon = True
            self._timer.start()
            return ticket

    def check(self, ticket):
        """Fence cancellation, deadline and replacement before any publication."""
        with self._lock:
            if not ticket.cancelled.is_set() and self._clock() >= ticket.deadline:
                ticket.failure = RuntimeErrorCode.TIMEOUT
                ticket.cancelled.set()
                if self._ticket is ticket:
                    self._clear(RuntimeErrorCode.TIMEOUT)
            if ticket.cancelled.is_set() or self._ticket is not ticket or self._closed:
                raise RuntimeCommandError(ticket.failure, "clip cancelled or expired")

    def publish(self, ticket, pcm, artifact_digest):
        with self._lock:
            self.check(ticket)
            self._producer = PCMPageProducer(
                pcm,
                request_id=ticket.request_id,
                source_digest=artifact_digest,
                snapshot_digest=ticket.intent["snapshot_digest"],
                request_digest=_digest(
                    {
                        "owner": self._identity,
                        "generation": ticket.generation,
                        "request_id": ticket.request_id,
                        **ticket.intent,
                    }
                ),
            )
            return {
                "clip_request_id": ticket.request_id,
                "manifest": asdict(self._producer.manifest),
                "manifest_id": self._producer.manifest.identity,
                "cursor": self._producer.manifest.cursor(0),
                "offset": 0,
                "expires_in_seconds": max(0.0, ticket.deadline - self._clock()),
            }

    def page(self, payload):
        """Serve only a fully bound cursor from the current immutable buffer."""
        if set(payload) != {"clip_request_id", "offset", "cursor"}:
            raise PCMError("page requires clip request, offset and cursor")
        require_integer(payload["offset"], "offset")
        if not isinstance(payload["clip_request_id"], str) or not _sha(
            payload["cursor"]
        ):
            raise PCMError("invalid page identity")
        with self._lock:
            ticket = self._ticket
            if ticket is None or ticket.request_id != payload["clip_request_id"]:
                raise RuntimeCommandError(
                    RuntimeErrorCode.STALE, "unknown clip request"
                )
            self.check(ticket)
            if self._producer is None:
                raise RuntimeCommandError(
                    RuntimeErrorCode.BUSY, "clip decode is pending"
                )
            page = self._producer.page(payload["offset"], cursor=payload["cursor"])
            result = asdict(page)
            result["data"] = base64.b64encode(page.data).decode("ascii")
            result["clip_request_id"] = ticket.request_id
            result["complete"] = (
                page.offset + len(page.data) == self._producer.manifest.pcm.total_bytes
            )
            self.check(ticket)
            return result

    def cancel(self, payload):
        """Cancel immediately without queueing behind the pending decode."""
        if (
            set(payload) != {"clip_request_id"}
            or not isinstance(payload["clip_request_id"], str)
            or not 0 < len(payload["clip_request_id"]) <= 128
        ):
            raise PCMError("cancel requires a bounded clip request id")
        with self._lock:
            active = (
                self._ticket is not None
                and self._ticket.request_id == payload["clip_request_id"]
            )
            if active:
                self._clear()
            return {"clip_request_id": payload["clip_request_id"], "cancelled": active}

    def abandon(self, ticket):
        with self._lock:
            if self._ticket is ticket:
                ticket.on_cancel = None
                self._clear()

    def close(self):
        """Idempotently fence pending work and release all cached PCM bytes."""
        with self._lock:
            self._closed = True
            self._clear(RuntimeErrorCode.SHUTTING_DOWN)


def _artifact_digest(path, check):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            check()
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    check()
    return digest.hexdigest()


class RuntimeVoicesMixin:
    """Voice clip operations use archive workers, independent of capture leases."""

    def _init_voice_clips(self, test_provider=None, clock=time.monotonic):
        self._voice_clip_test_provider = test_provider
        self._voice_clip_clock = clock
        self._voice_clip_owners = set()
        self._voice_clip_stopping = False
        self._voice_clip_owners_lock = threading.Lock()
        self._default_voice_clip_owner = self.create_voice_clip_owner()

    def create_voice_clip_owner(self):
        """Create an isolated connection owner; no production resolver is enabled."""
        owner = VoiceClipOwner(self._voice_clip_clock)
        with self._voice_clip_owners_lock:
            self._voice_clip_owners.add(owner)
            if self._voice_clip_stopping or self._closed.is_set():
                owner.close()
        return owner

    def release_voice_clip_owner(self, owner):
        owner.close()
        with self._voice_clip_owners_lock:
            self._voice_clip_owners.discard(owner)

    def shutdown_voice_clips(self):
        with self._voice_clip_owners_lock:
            self._voice_clip_stopping = True
            for owner in self._voice_clip_owners:
                owner.close()
            self._voice_clip_owners.clear()

    def _voice_response(self, command, owner, ticket=None):
        try:
            if not self.accepting or self._archive_shutting_down:
                raise RuntimeCommandError(
                    RuntimeErrorCode.SHUTTING_DOWN, "voice clip service shutting down"
                )
            if command.name is CommandName.VOICE_CLIP_CANCEL:
                payload = owner.cancel(command.payload)
            elif command.name is CommandName.VOICE_CLIP_PAGE:
                payload = owner.page(command.payload)
            else:
                owner.check(ticket)
                provider = self._voice_clip_test_provider
                if provider is None:
                    raise RuntimeCommandError(
                        RuntimeErrorCode.UNAVAILABLE,
                        "voice clips unavailable until authoritative "
                        "source/clock/span qualification",
                    )
                intent = ticket.intent
                snapshot = self.document_store.snapshot_for_job(
                    intent["recording_id"], intent["expected_revision"]
                ).to_dict()
                if (
                    snapshot["source_digest"] != intent["expected_source_sha256"]
                    or snapshot["projection_digest"] != intent["snapshot_digest"]
                ):
                    raise DocumentConflictError("stale clip source or snapshot")
                if not any(
                    e["entry_id"] == intent["entry_id"] and not e["is_deleted"]
                    for e in snapshot["entries"]
                ):
                    raise PCMError("unknown or deleted clip entry")
                owner.check(ticket)
                span = provider(snapshot, intent["entry_id"])
                if not isinstance(span, SyntheticSourceSpan) or not _sha(
                    span.artifact_sha256
                ):
                    raise PCMError(
                        "test provider must return explicit synthetic span provenance"
                    )

                def check():
                    owner.check(ticket)

                artifact = _artifact_digest(Path(span.path), check)
                if artifact != span.artifact_sha256:
                    raise DocumentConflictError("source artifact digest changed")
                pcm = decode_source_span(
                    span.path,
                    start_frame=span.start_frame,
                    frame_count=span.frame_count,
                    check=check,
                )
                if _artifact_digest(Path(span.path), check) != artifact:
                    raise DocumentConflictError("source artifact changed during decode")
                # Edits during IO cannot publish stale audio.
                current = self.document_store.snapshot_for_job(
                    intent["recording_id"], intent["expected_revision"]
                )
                if current.projection_digest != intent["snapshot_digest"]:
                    raise DocumentConflictError("clip snapshot changed during decode")
                payload = owner.publish(ticket, pcm, artifact)
            response = RuntimeResponse(
                command.request_id,
                True,
                self.state,
                payload=payload,
                command=command.name.value,
            )
            from scarecrow.native_bridge.framing import BRIDGE_PROTOCOL, encode_frame

            encode_frame({"protocol": BRIDGE_PROTOCOL, **response.to_message()})
            return response
        except RuntimeCommandError as exc:
            code = exc.code
            error = str(exc)
        except DocumentConflictError as exc:
            code, error = RuntimeErrorCode.STALE, str(exc)
        except (
            PCMError,
            PageError,
            DocumentValidationError,
            ValueError,
            TypeError,
        ) as exc:
            code, error = RuntimeErrorCode.DOCUMENT_VALIDATION, str(exc)
        except Exception:
            code, error = (
                RuntimeErrorCode.UNAVAILABLE,
                "synthetic clip source unavailable",
            )
        if ticket is not None:
            owner.abandon(ticket)
        return RuntimeResponse(
            command.request_id,
            False,
            self.state,
            error_code=code,
            error=error,
            command=command.name.value,
        )

    def dispatch_voice_clip_operation(
        self, command, *, owner=None, deadline=None, on_complete=None
    ):
        """Reserve Open synchronously; run IO off-loop; Cancel bypasses the queue."""
        owner = owner or self._default_voice_clip_owner
        now = self._voice_clip_clock()
        token = OperationToken(
            command.request_id, 0, OperationKind.COMMAND, now, now + 30.0
        )
        future = Future()
        ticket = None
        finish_lock = threading.Lock()

        def finish(response):
            with finish_lock:
                if future.done():
                    return
                future.set_result(make_outcome(response))
            if ticket is not None and response.ok:
                with owner._lock:
                    ticket.on_cancel = None
            if on_complete is not None:
                try:
                    on_complete(future.result())
                except Exception:
                    from .primitives import log

                    log.exception("voice clip completion callback failed")

        def make_outcome(response):
            outcome = OperationOutcome(
                command.request_id,
                0,
                OperationKind.COMMAND,
                OperationState.COMPLETED if response.ok else OperationState.FAILED,
                response.ok,
                result=response,
                admitted_at=now,
                completed_at=self._voice_clip_clock(),
            )
            return outcome

        if command.name is CommandName.VOICE_CLIP_CANCEL:
            finish(self._voice_response(command, owner))
            return OperationHandle(token, future)
        try:
            if deadline is not None and (
                type(deadline) not in (int, float)
                or not math.isfinite(deadline)
                or deadline <= 0
            ):
                raise PCMError("deadline must be finite and positive")
            request_deadline = now + min(30.0, deadline or 30.0)
            if command.name is CommandName.VOICE_CLIP_OPEN:
                ticket = owner.begin(command, deadline)
                with owner._lock:
                    ticket.on_cancel = lambda: finish(
                        RuntimeResponse(
                            command.request_id,
                            False,
                            self.state,
                            error_code=ticket.failure,
                            error="clip cancelled or expired",
                            command=command.name.value,
                        )
                    )
                    if ticket.cancelled.is_set():
                        ticket.on_cancel()
            if not self.accepting or self._archive_shutting_down:
                raise RuntimeCommandError(
                    RuntimeErrorCode.SHUTTING_DOWN, "voice clip service shutting down"
                )

            def run():
                if self._voice_clip_clock() >= request_deadline:
                    if ticket is not None:
                        owner.abandon(ticket)
                    finish(
                        RuntimeResponse(
                            command.request_id,
                            False,
                            self.state,
                            error_code=RuntimeErrorCode.TIMEOUT,
                            error="clip task expired before execution",
                            command=command.name.value,
                        )
                    )
                else:
                    finish(self._voice_response(command, owner, ticket))

            self._archive_executor.submit(run)
        except (RuntimeCommandError, PCMError, RuntimeError) as exc:
            if ticket is not None:
                owner.abandon(ticket)
            code = (
                exc.code
                if isinstance(exc, RuntimeCommandError)
                else RuntimeErrorCode.DOCUMENT_VALIDATION
                if isinstance(exc, PCMError)
                else RuntimeErrorCode.BUSY
                if "queue full" in str(exc)
                else RuntimeErrorCode.SHUTTING_DOWN
            )
            finish(
                RuntimeResponse(
                    command.request_id,
                    False,
                    self.state,
                    error_code=code,
                    error=str(exc),
                    command=command.name.value,
                )
            )
        return OperationHandle(token, future)
