"""Connection-owned verified PCM transport for recordings and references."""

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


def _bounded_identity(value, maximum=128) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        return len(value.encode("utf-8")) <= maximum
    except UnicodeEncodeError:
        return False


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
    source_locator: dict | None = None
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
        reference_required = {"person_id", "reference_id"}
        if set(payload) == reference_required:
            for key in reference_required:
                if not _bounded_identity(payload[key]):
                    raise PCMError(f"{key} must be a bounded non-empty string")
            required = reference_required
        else:
            required = {
                "recording_id",
                "entry_id",
                "expected_revision",
                "expected_source_sha256",
                "snapshot_digest",
            }
        if set(payload) != required:
            raise PCMError("open requires one supported exact payload shape")
        reference_mode = set(payload) == reference_required
        if not reference_mode:
            for key in ("recording_id", "entry_id"):
                if not _bounded_identity(payload[key]):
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

    def page(self, payload, *, source_is_current=None):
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
            if source_is_current is not None:
                self._require_current_source(ticket, source_is_current)
            page = self._producer.page(payload["offset"], cursor=payload["cursor"])
            if source_is_current is not None:
                self._require_current_source(ticket, source_is_current)
            result = asdict(page)
            result["data"] = base64.b64encode(page.data).decode("ascii")
            result["clip_request_id"] = ticket.request_id
            result["complete"] = (
                page.offset + len(page.data) == self._producer.manifest.pcm.total_bytes
            )
            self.check(ticket)
            return result

    def _require_current_source(self, ticket, check):
        """Clear cached bytes when their document or saved reference goes stale."""
        try:
            current = check(ticket) is True
        except Exception:
            current = False
        if not current:
            self._clear(RuntimeErrorCode.STALE)
            raise RuntimeCommandError(
                RuntimeErrorCode.STALE, "saved voice reference changed"
            )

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
        self._voice_clip_owners_lock = threading.RLock()
        self._default_voice_clip_owner = self.create_voice_clip_owner()
        self._voice_reference_lifecycle = None
        self._managed_voice_evidence = None

    def _get_reference_lifecycle(self):
        """Return the one runtime-owned local reference lifecycle service."""
        with self._voice_clip_owners_lock:
            if self._voice_reference_lifecycle is None:
                from scarecrow.managed_voice_evidence import ManagedVoiceEvidence
                from scarecrow.voice_reference_lifecycle import ReferenceLifecycle

                evidence = ManagedVoiceEvidence(self.document_store)
                self._voice_reference_lifecycle = ReferenceLifecycle(
                    self.document_store.recordings_root, evidence=evidence
                )
                evidence.lifecycle = self._voice_reference_lifecycle
                self._managed_voice_evidence = evidence
            return self._voice_reference_lifecycle

    def _get_managed_voice_evidence(self):
        """Return the one runtime-owned corrected-recording evidence service."""
        with self._voice_clip_owners_lock:
            if self._managed_voice_evidence is None:
                self._get_reference_lifecycle()
            return self._managed_voice_evidence

    def _clip_document_is_current(self, ticket):
        """Check revision and transcript identity without reopening source audio."""
        intent = ticket.intent
        locator = ticket.source_locator
        try:
            recording_id = (
                locator["recording_id"]
                if locator is not None
                else intent["recording_id"]
            )
            document = self.document_store.load_document(recording_id)
            if (
                document.has_conflict
                or document.is_read_only
                or not document.correction_state_available
            ):
                return False
            if locator is None:
                return (
                    document.revision == intent["expected_revision"]
                    and document.source_sha256 == intent["expected_source_sha256"]
                )
            if document.revision != locator["document_revision"]:
                return False
            entry = next(
                (
                    row
                    for row in document.entries
                    if row.entry_id == locator["entry_id"]
                ),
                None,
            )
            return bool(
                entry is not None
                and entry.entry_type == "transcript"
                and not entry.is_deleted
                and entry.entry_id == f"line_{entry.line_index}"
                and entry.source == locator["source"]
                and entry.source_digest == locator["source_digest"]
            )
        except Exception:
            return False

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

                def source_is_current(active_ticket):
                    if not self._clip_document_is_current(active_ticket):
                        return False
                    if active_ticket.source_locator is None:
                        return True
                    lifecycle = self._get_reference_lifecycle()
                    checker = getattr(lifecycle, "reference_owns_locator", None)
                    if callable(checker):
                        return checker(
                            active_ticket.intent["person_id"],
                            active_ticket.intent["reference_id"],
                            active_ticket.source_locator,
                        )
                    locator = lifecycle.locator(
                        active_ticket.intent["person_id"],
                        active_ticket.intent["reference_id"],
                    )
                    return locator == active_ticket.source_locator

                payload = owner.page(
                    command.payload,
                    source_is_current=source_is_current,
                )
            else:
                owner.check(ticket)
                intent = ticket.intent
                if set(intent) == {"person_id", "reference_id"}:
                    person_id, reference_id = (
                        intent["person_id"],
                        intent["reference_id"],
                    )
                    lifecycle = self._get_reference_lifecycle()
                    lookup = getattr(lifecycle, "locator_binding", None)
                    locator = (
                        lookup(person_id, reference_id)
                        if callable(lookup)
                        else lifecycle.locator(person_id, reference_id)
                    )
                    if not isinstance(locator, dict):
                        raise DocumentConflictError(
                            "saved reference is no longer playable"
                        )

                    def reference_is_current():
                        checker = getattr(lifecycle, "reference_owns_locator", None)
                        if callable(checker):
                            return checker(person_id, reference_id, locator)
                        return lifecycle.locator(person_id, reference_id) == locator

                    if not reference_is_current():
                        raise DocumentConflictError(
                            "saved reference is no longer current"
                        )

                    def check():
                        owner.check(ticket)

                    evidence = self._get_managed_voice_evidence().resolve_locator(
                        locator, check=check
                    )
                    owner.check(ticket)
                    if not reference_is_current():
                        raise DocumentConflictError(
                            "saved reference changed during playback"
                        )
                    ticket.source_locator = locator
                    ticket.intent["snapshot_digest"] = evidence.evidence_digest
                    ticket.intent["source_digest"] = evidence.source_audio_sha256
                    payload = owner.publish(
                        ticket,
                        evidence.canonical_pcm,
                        evidence.source_audio_sha256,
                    )
                    payload["person_id"] = person_id
                    payload["reference_id"] = reference_id
                else:
                    provider = self._voice_clip_test_provider
                    if provider is None:
                        raise RuntimeCommandError(
                            RuntimeErrorCode.UNAVAILABLE,
                            "voice clips unavailable until a saved exact reference "
                            "exists",
                        )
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
                            "test provider must return explicit synthetic span "
                            "provenance"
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
                        raise DocumentConflictError(
                            "source artifact changed during decode"
                        )
                    current = self.document_store.snapshot_for_job(
                        intent["recording_id"], intent["expected_revision"]
                    )
                    if current.projection_digest != intent["snapshot_digest"]:
                        raise DocumentConflictError(
                            "clip snapshot changed during decode"
                        )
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
                "voice clip source unavailable",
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
