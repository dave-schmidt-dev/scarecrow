"""Literal loopback endpoint policy and a bounded HTTP transport for local services.

Only ``http://127.0.0.1[:port]`` and ``http://[::1][:port]`` are accepted. Names
(including ``localhost``) are rejected because they require resolution; so are
credentials, queries, fragments, paths, and every other scheme. The transport
uses ``http.client`` directly: it never reads proxy environment variables,
never follows redirects, never sends credentials, enforces a finite total
deadline, supports cancellation, and caps the response size. The listener
must be owned by the current user: the listening socket's owner is looked up
by port (never by walking every process) and verified before any request byte
is sent, so a squatting process of another user never receives a transcript.
"""

from __future__ import annotations

import http.client
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from urllib.parse import urlsplit


class ServiceError(Exception):
    """A closed local-service failure. ``code`` is stable; text never has bodies."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


_NETLOC = re.compile(r"(127\.0\.0\.1|\[::1\])(?::([0-9]{1,5}))?")


@dataclass(frozen=True)
class Endpoint:
    """A validated literal loopback origin."""

    host: str
    port: int

    @property
    def origin(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{self.port}"


def parse_endpoint(value: object, *, default_port: int | None = None) -> Endpoint:
    """Validate ``value`` as a literal loopback origin or raise ``ServiceError``."""
    if not isinstance(value, str) or not value or len(value) > 256:
        raise ServiceError("endpoint_rejected", "endpoint must be a short string")
    if any(ord(c) < 33 or ord(c) > 126 for c in value):
        raise ServiceError("endpoint_rejected", "endpoint has invalid characters")
    try:
        parts = urlsplit(value)
    except ValueError as exc:
        raise ServiceError("endpoint_rejected", "endpoint is malformed") from exc
    if parts.scheme != "http":
        raise ServiceError("endpoint_rejected", "only http loopback is supported")
    if "@" in parts.netloc:
        raise ServiceError("endpoint_rejected", "credentials are not accepted")
    if parts.path not in ("", "/") or parts.query or parts.fragment or ";" in value:
        raise ServiceError("endpoint_rejected", "endpoint must be an origin only")
    match = _NETLOC.fullmatch(parts.netloc)
    if match is None:
        raise ServiceError(
            "endpoint_rejected", "only literal 127.0.0.1 or [::1] is accepted"
        )
    port = int(match.group(2)) if match.group(2) else default_port
    if port is None or not 1 <= port <= 65535:
        raise ServiceError("endpoint_rejected", "invalid port")
    return Endpoint("::1" if match.group(1) == "[::1]" else "127.0.0.1", port)


class CancelToken:
    """Thread-safe cancellation that also aborts an in-flight socket."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._closers: list[Callable[[], None]] = []

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def cancel(self) -> None:
        with self._lock:
            self._event.set()
            closers, self._closers = self._closers, []
        for closer in closers:
            closer()

    def _register(self, closer: Callable[[], None]) -> None:
        with self._lock:
            if not self._event.is_set():
                self._closers.append(closer)
                return
        closer()


_PEER_POLL_SECONDS = 0.05
# A real local service accepts at once; a short window keeps an untrusted
# listener from pinning a long generation timeout in a lookup polling loop.
# The window also has to cover one ``lsof`` spawn on a heavily loaded host.
_PEER_VERIFY_SECONDS = 5.0
_LSOF = "/usr/sbin/lsof"


def _listener_uids(port: int, timeout: float) -> set[int] | None:
    """Return the uids of the processes listening on loopback TCP ``port``.

    A direct per-port lookup (``lsof -iTCP:<port> -sTCP:LISTEN``) replaces the
    old walk over every process, whose cost grew with host load and made the
    bound unreachable at high load average. ``-b`` and ``-w`` keep lsof from
    blocking on or warning about unreachable network mounts. Unprivileged
    lsof only reports this user's processes, so a foreign-owned listener
    yields an empty set.

    Returns ``None`` when the lookup itself failed or timed out.
    """
    if timeout <= 0:
        return None
    try:
        result = subprocess.run(
            [_LSOF, "-nP", "-b", "-w", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpu"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    # lsof exits 1 with no output when nothing matches: a valid empty answer.
    if result.returncode not in (0, 1):
        return None
    uids: set[int] = set()
    for line in result.stdout.splitlines():
        if line.startswith("u"):
            try:
                uids.add(int(line[1:]))
            except ValueError:
                return None
    return uids


def _listener_owned_by_current_user(endpoint: Endpoint, timeout: float) -> bool | None:
    """Classify the loopback listener on ``endpoint``'s port by owner.

    Returns True when every listener on the port has our effective uid,
    False when none is visible to this user or any belongs to another uid
    (definitively untrusted), and None when the lookup itself failed or timed
    out (retryable; callers must still treat it as untrusted at the bound).
    """
    uids = _listener_uids(endpoint.port, timeout)
    if uids is None:
        return None
    return bool(uids) and uids == {os.geteuid()}


def _verify_peer(
    endpoint: Endpoint,
    deadline: float,
    cancel: CancelToken,
) -> None:
    """Prove the connected listener is user-owned, or raise.

    A definite foreign or missing owner is refused at once; a failed or
    timed-out lookup is retried until ``_PEER_VERIFY_SECONDS``, ``deadline``
    (monotonic) or ``cancel``, never sleeping past them, and then fails closed.
    """
    deadline = min(deadline, time.monotonic() + _PEER_VERIFY_SECONDS)
    while True:
        if cancel.cancelled:
            raise ServiceError("cancelled")
        owned = _listener_owned_by_current_user(
            endpoint, max(deadline - time.monotonic(), 0.0)
        )
        if owned:
            return
        remaining = deadline - time.monotonic()
        if owned is False or remaining <= 0:
            break
        # Event.wait wakes immediately on cancel instead of sleeping it out.
        cancel._event.wait(min(_PEER_POLL_SECONDS, remaining))
    if cancel.cancelled:
        raise ServiceError("cancelled")
    raise ServiceError(
        "service_untrusted", "loopback listener is not owned by this user"
    )


def request(
    endpoint: Endpoint,
    method: str,
    path: str,
    body: bytes | None = None,
    *,
    timeout: float,
    max_bytes: int,
    cancel: CancelToken | None = None,
) -> bytes:
    """Perform one bounded request and return the 2xx body bytes.

    The listener's owner is verified after connect and before any byte is sent.

    Raises ``ServiceError`` with code ``timeout``, ``cancelled``,
    ``service_unavailable``, ``service_untrusted``, ``service_lost``,
    ``redirect_rejected``, ``authentication_required``, ``http_error`` or
    ``response_too_large``.
    """
    if not 0 < timeout <= 3600 or not 0 < max_bytes <= 64 * 1024**2:
        raise ServiceError("invalid_request", "timeout/size bound")
    if not path.startswith("/") or method not in ("GET", "POST"):
        raise ServiceError("invalid_request", "method/path")
    cancel = cancel or CancelToken()
    if cancel.cancelled:
        raise ServiceError("cancelled")
    connection = http.client.HTTPConnection(
        endpoint.host, endpoint.port, timeout=timeout
    )
    fired = threading.Event()

    def abort() -> None:
        sock = connection.sock
        if sock is not None:
            with suppress(OSError):
                sock.shutdown(2)
        connection.close()

    def on_deadline() -> None:
        fired.set()
        abort()

    deadline = time.monotonic() + timeout
    timer = threading.Timer(timeout, on_deadline)
    timer.daemon = True
    timer.start()
    cancel._register(abort)
    headers = {"Accept": "application/json", "Connection": "close"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    try:
        try:
            connection.connect()
            _verify_peer(endpoint, deadline, cancel)
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            status = response.status
            if 300 <= status < 400:
                raise ServiceError("redirect_rejected", f"status {status}")
            if status in (401, 403):
                raise ServiceError("authentication_required", f"status {status}")
            if not 200 <= status < 300:
                raise ServiceError("http_error", f"status {status}")
            data = response.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise ServiceError("response_too_large", f"over {max_bytes} bytes")
            if response.length:
                # Content-Length promised more bytes than arrived (read(n) is lenient).
                raise ServiceError("service_lost", "truncated response")
            return data
        except ServiceError:
            raise
        except (http.client.HTTPException, OSError, ValueError) as exc:
            if cancel.cancelled:
                raise ServiceError("cancelled") from exc
            if fired.is_set() or isinstance(exc, TimeoutError):
                raise ServiceError("timeout", f"over {timeout:g}s") from exc
            if isinstance(exc, ConnectionRefusedError):
                raise ServiceError("service_unavailable", "connection refused") from exc
            raise ServiceError("service_lost", type(exc).__name__) from exc
    finally:
        timer.cancel()
        connection.close()
