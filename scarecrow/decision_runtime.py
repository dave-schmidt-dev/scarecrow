"""Decision request adapters for native clients.

The adapters depend only on runtime protocol values.  They never import audio,
capture, or presentation implementations.
"""

from __future__ import annotations

import json
import logging
import threading
from collections import deque
from collections.abc import Callable, Mapping
from concurrent.futures import CancelledError, Future
from concurrent.futures import TimeoutError as FutureTimeout
from pathlib import Path
from typing import Protocol, runtime_checkable
from uuid import uuid4

from scarecrow.atomic_io import atomic_write_bytes
from scarecrow.runtime_protocol import DecisionKind, DecisionRequest, DecisionResult
from scarecrow.session_layout import NATIVE_DECISIONS

log = logging.getLogger(__name__)


def parse_decision_result(
    payload: Mapping[str, object], request_id: str
) -> DecisionResult:
    """Parse a decision response without resolving or publishing it."""
    raw_kind = payload.get("kind")
    kind = (
        raw_kind if isinstance(raw_kind, DecisionKind) else DecisionKind(str(raw_kind))
    )
    accepted = bool(payload.get("accepted", True))
    return DecisionResult(
        request_id,
        kind,
        payload.get("value"),
        accepted=accepted,
        note=payload.get("note") if isinstance(payload.get("note"), str) else None,
    )


@runtime_checkable
class DecisionAdapter(Protocol):
    """Structural interface for a decision request/response adapter."""

    def request(self, request: DecisionRequest) -> DecisionResult | None: ...


class QueueDecisionAdapter(DecisionAdapter):
    """Decision adapter for a non-terminal client.

    Requests are delivered through ``on_request`` when supplied; otherwise
    callers can poll :meth:`pending`.  ``resolve`` completes the matching
    future, which is how the socket bridge answers a request without reading a
    terminal or editor.
    """

    def __init__(
        self, on_request: Callable[[DecisionRequest], object] | None = None
    ) -> None:
        self._on_request = on_request
        self._pending: deque[DecisionRequest] = deque()
        self._futures: dict[str, Future[DecisionResult]] = {}
        self._lock = threading.Lock()

    def request(self, request: DecisionRequest) -> DecisionResult | None:
        with self._lock:
            future: Future[DecisionResult] = Future()
            self._futures[request.request_id] = future
            self._pending.append(request)
        return self._notify_request(request)

    def _notify_request(self, request: DecisionRequest) -> DecisionResult | None:
        """Invoke presentation callbacks without holding adapter state locks."""
        if self._on_request is not None:
            try:
                immediate = self._on_request(request)
            except Exception:
                log.exception("decision adapter callback failed")
                immediate = None
            if isinstance(immediate, DecisionResult):
                self.resolve(immediate)
                return immediate
            if immediate is not None:
                result = DecisionResult(request.request_id, request.kind, immediate)
                self.resolve(result)
                return result
        return None

    def _prepare_waiter_locked(
        self, request: DecisionRequest
    ) -> tuple[DecisionResult | None, Future[DecisionResult] | None, bool]:
        future = self._futures.get(request.request_id)
        if future is not None:
            expected = next(
                (r for r in self._pending if r.request_id == request.request_id), None
            )
            if expected is not None and expected.kind is not request.kind:
                raise ValueError("pending decision kind mismatch")
            return None, future, False
        future = Future()
        self._futures[request.request_id] = future
        self._pending.append(request)
        return None, future, True

    def request_with_waiter(
        self, request: DecisionRequest
    ) -> tuple[DecisionResult | None, Future[DecisionResult] | None, bool]:
        """Atomically capture the exact waiter before any request notification.

        Resolution may retire the registry entry while the caller retains this
        handle. The legacy wait-by-ID behavior intentionally remains unchanged.
        """
        with self._lock:
            immediate, future, created = self._prepare_waiter_locked(request)
        if immediate is None and created:
            immediate = self._notify_request(request)
        return immediate, future, created

    def wait_for_decision(
        self,
        request: DecisionRequest,
        waiter: Future[DecisionResult] | None,
        *,
        wait: float | None,
        clock: Callable[[], float],
        heartbeat: Callable[[], object],
    ) -> DecisionResult | None:
        """Wait for the captured waiter under the caller's wait policy.

        ``wait`` is ``None`` for unbounded human review and otherwise an
        explicit deadline in seconds measured on ``clock``. Polls stay bounded
        at five-second heartbeats announced through ``heartbeat``, and
        cancellation stops the wait. An expired request is retired by its
        exact waiter; a resolution that won the expiry race keeps its real
        answer within a bounded grace poll.
        """
        deadline = None if wait is None else clock() + wait
        result: DecisionResult | None = None
        while result is None:
            remaining = float("inf") if deadline is None else deadline - clock()
            if remaining <= 0:
                break
            if waiter is None:
                break
            try:
                result = waiter.result(timeout=min(5.0, remaining))
            except FutureTimeout:
                result = None
            except (CancelledError, RuntimeError):
                break
            if result is None and remaining > 5.0:
                heartbeat()
        if (
            result is None
            and waiter is not None
            and deadline is not None
            and not self.expire(request.request_id, waiter=waiter)
        ):
            # Resolve may have won the lock but still be delivering its
            # result outside it. Keep that real answer, with bounded grace.
            try:
                result = waiter.result(timeout=5.0)
            except (CancelledError, FutureTimeout, RuntimeError):
                result = None
        return result

    def pending(self) -> list[DecisionRequest]:
        with self._lock:
            items = list(self._pending)
            self._pending.clear()
            return items

    def resolve(self, result: DecisionResult) -> bool:
        with self._lock:
            expected = next(
                (
                    request
                    for request in self._pending
                    if request.request_id == result.request_id
                ),
                None,
            )
            if expected is not None and expected.kind is not result.kind:
                return False
            future = self._futures.pop(result.request_id, None)
        if future is None:
            return False
        future.set_result(result)
        return True

    def has_request(self, request_id: str) -> bool:
        """Return whether *request_id* is currently unresolved."""
        with self._lock:
            return request_id in self._futures

    def expire(
        self, request_id: str, *, waiter: Future[DecisionResult] | None = None
    ) -> bool:
        """Retire an unanswered request without creating a human decision.

        The exact waiter guards against expiring a newer request reusing the ID.
        Resolution and expiry compete under the same lock; callbacks run outside it.
        """
        with self._lock:
            future = self._futures.get(request_id)
            if future is None or (waiter is not None and future is not waiter):
                return False
            self._expire_request_locked(request_id)
            self._futures.pop(request_id)
            self._pending = deque(
                request for request in self._pending if request.request_id != request_id
            )
        future.cancel()
        return True

    def _expire_request_locked(self, request_id: str) -> None:
        """Retire durable state before removing its waiter (adapter lock held)."""

    def resolve_processing_control(self, action: str) -> int:
        """Resolve every current waiter with one non-user control result."""
        with self._lock:
            requests = [
                request
                for request in self._pending
                if request.request_id in self._futures
            ]
        resolved = 0
        for request in requests:
            if self.resolve(
                DecisionResult(
                    request.request_id,
                    request.kind,
                    {"action": action},
                    accepted=True,
                )
            ):
                resolved += 1
        return resolved

    def wait(
        self, request_id: str, timeout: float | None = None
    ) -> DecisionResult | None:
        with self._lock:
            future = self._futures.get(request_id)
        if future is None:
            return None
        try:
            return future.result(timeout=timeout)
        except (CancelledError, FutureTimeout, RuntimeError):
            return None


def journal_has_records(session_dir: Path) -> bool:
    """Return True once the recording's decision journal holds evidence.

    A journal is evidence only once it holds a request or receipt. It is
    found through the session layout, so a hidden recording's journal
    counts exactly as a flat one's does.
    """
    journal = NATIVE_DECISIONS.at(Path(session_dir))
    if journal.is_symlink() or (journal.exists() and not journal.is_dir()):
        return True
    return journal.is_dir() and any(
        p.is_symlink() or not p.is_dir() for p in journal.rglob("*")
    )


class DurableDecisionAdapter(QueueDecisionAdapter):
    """Queue adapter with an atomic per-session request journal."""

    JOURNAL_DIR = NATIVE_DECISIONS.name  # layout-ok: name: test-facing alias

    def _expire_request_locked(self, request_id: str) -> None:
        journal = self._journal_dir
        if journal is not None:
            request_path = journal / f"{request_id}.json"
            if request_path.exists():
                expired = journal / "expired"
                expired.mkdir(exist_ok=True)
                request_path.rename(expired / f"{request_id}-{uuid4().hex}.json")
        self._replayed.discard(request_id)

    def __init__(
        self, on_request: Callable[[DecisionRequest], object] | None = None
    ) -> None:
        super().__init__(on_request=on_request)
        self._journal_dir: Path | None = None
        self._replayed: set[str] = set()

    @staticmethod
    def _atomic_write(path: Path, payload: Mapping[str, object]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(
            path,
            json.dumps(dict(payload), sort_keys=True, separators=(",", ":")).encode(),
        )

    def bind_session(self, session_dir: Path | str) -> None:
        """Bind and load unresolved requests left by an earlier process."""
        journal = NATIVE_DECISIONS.at(Path(session_dir))
        journal.mkdir(parents=True, exist_ok=True)
        (journal / "resolved").mkdir(exist_ok=True)
        stale_futures: tuple[Future[DecisionResult], ...] = ()
        with self._lock:
            if self._journal_dir != journal:
                stale_futures = tuple(self._futures.values())
                self._pending.clear()
                self._futures.clear()
            self._journal_dir = journal
            self._replayed.clear()
            for path in sorted(journal.glob("*.json")):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    request = DecisionRequest(
                        request_id=str(data["request_id"]),
                        kind=DecisionKind(str(data["kind"])),
                        prompt=str(data["prompt"]),
                        options=tuple(str(v) for v in data.get("options", [])),
                        context=dict(data.get("context", {})),
                    )
                except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
                    log.exception("malformed durable decision request: %s", path)
                    continue
                if request.request_id not in self._futures:
                    self._futures[request.request_id] = Future()
                    self._pending.append(request)
        for future in stale_futures:
            future.cancel()

    def request(self, request: DecisionRequest) -> DecisionResult | None:
        return self.request_with_waiter(request)[0]

    def _prepare_waiter_locked(
        self, request: DecisionRequest
    ) -> tuple[DecisionResult | None, Future[DecisionResult] | None, bool]:
        # Serialize receipt inspection and registration with resolve/bind_session.
        # Only internal journal I/O runs here; callbacks run after lock release.
        journal = self._journal_dir
        if journal is not None:
            resolved = journal / "resolved" / f"{request.request_id}.json"
            if resolved.exists():
                try:
                    data = json.loads(resolved.read_text(encoding="utf-8"))
                    if DecisionKind(str(data["kind"])) is not request.kind:
                        raise ValueError("resolved decision kind mismatch")
                    accepted = bool(data.get("accepted", True))
                    # Speaker rejection means Skip, a terminal human answer.
                    # Other rejected decisions still support correction retries.
                    if accepted or request.kind is DecisionKind.SPEAKER:
                        return (
                            DecisionResult(
                                request.request_id,
                                request.kind,
                                data.get("value"),
                                accepted=accepted,
                                note=data.get("note")
                                if isinstance(data.get("note"), str)
                                else None,
                            ),
                            None,
                            False,
                        )
                except (OSError, ValueError, KeyError, json.JSONDecodeError):
                    log.exception("malformed durable decision result: %s", resolved)
                    return None, None, False
            if request.request_id in self._futures:
                return super()._prepare_waiter_locked(request)
            self._atomic_write(
                journal / f"{request.request_id}.json", request.to_payload()
            )
        return super()._prepare_waiter_locked(request)

    def _forget_withdrawn(self) -> None:
        """Drop pending requests whose journal file was withdrawn (lock held).

        A superseded request moves out of the journal; it must no longer replay
        or accept an answer.
        """
        journal = self._journal_dir
        if journal is None:
            return
        withdrawn = {
            request.request_id
            for request in self._pending
            if not (journal / f"{request.request_id}.json").exists()
        }
        for request_id in withdrawn:
            future = self._futures.pop(request_id, None)
            if future is not None:
                future.cancel()
        if withdrawn:
            self._pending = deque(
                r for r in self._pending if r.request_id not in withdrawn
            )

    def replay(self) -> list[DecisionRequest]:
        """Return each unresolved request once for the current connection."""
        with self._lock:
            self._forget_withdrawn()
            requests = [
                request
                for request in self._pending
                if request.request_id not in self._replayed
            ]
            self._replayed.update(request.request_id for request in requests)
            return requests

    def reconnect(self) -> None:
        """Permit one replay of each still-unresolved request."""
        with self._lock:
            self._replayed.clear()

    def resolve(self, result: DecisionResult) -> bool:
        with self._lock:
            self._forget_withdrawn()
            journal = self._journal_dir
            request_path = journal / f"{result.request_id}.json" if journal else None
            resolved_path = (
                journal / "resolved" / f"{result.request_id}.json" if journal else None
            )
            future = self._futures.get(result.request_id)
            expected_kind: DecisionKind | None = None
            expected = next(
                (
                    request
                    for request in self._pending
                    if request.request_id == result.request_id
                ),
                None,
            )
            if expected is not None:
                expected_kind = expected.kind
            if resolved_path is not None and resolved_path.exists():
                try:
                    resolved_data = json.loads(
                        resolved_path.read_text(encoding="utf-8")
                    )
                    if DecisionKind(str(resolved_data["kind"])) is not result.kind:
                        return False
                    if bool(resolved_data.get("accepted", True)):
                        return True
                    if result.kind is DecisionKind.SPEAKER:
                        return not result.accepted
                except (OSError, ValueError, KeyError, json.JSONDecodeError):
                    return False
            if future is None:
                return False
            if (
                expected_kind is None
                and request_path is not None
                and request_path.exists()
            ):
                try:
                    request_data = json.loads(request_path.read_text(encoding="utf-8"))
                    expected_kind = DecisionKind(str(request_data["kind"]))
                except (OSError, ValueError, KeyError, json.JSONDecodeError):
                    return False
            if expected_kind is None or expected_kind is not result.kind:
                return False
            if resolved_path is not None and (
                result.accepted or result.kind is DecisionKind.SPEAKER
            ):
                self._atomic_write(
                    resolved_path,
                    {
                        "request_id": result.request_id,
                        "kind": result.kind.value,
                        "value": result.value,
                        "accepted": result.accepted,
                        "note": result.note,
                    },
                )
                if request_path is not None:
                    request_path.unlink(missing_ok=True)
            self._futures.pop(result.request_id, None)
            self._pending = deque(
                request
                for request in self._pending
                if request.request_id != result.request_id
            )
        future.set_result(result)
        return True


__all__ = [
    "DecisionAdapter",
    "DurableDecisionAdapter",
    "QueueDecisionAdapter",
]
