"""Peer ownership verification before any request byte (fixture servers only)."""

import os
import subprocess
import threading
import time

import pytest

from scarecrow.components import endpoint_policy
from scarecrow.components.endpoint_policy import (
    CancelToken,
    ServiceError,
    parse_endpoint,
    request,
)
from tests._service_fixtures import FixtureServer, jbytes

ROUTES = {("GET", "/x"): jbytes({"ok": 1}), ("POST", "/x"): jbytes({"ok": 2})}


def _untrusted(monkeypatch):
    monkeypatch.setattr(
        endpoint_policy,
        "_listener_owned_by_current_user",
        lambda endpoint, timeout: False,
    )


def test_real_lookup_accepts_in_process_fixture_server():
    with FixtureServer(ROUTES) as server:
        body = request(
            parse_endpoint(server.origin), "GET", "/x", timeout=5, max_bytes=1024
        )
    assert body == jbytes({"ok": 1})


@pytest.mark.parametrize("method,body", [("GET", None), ("POST", b'{"t":"secret"}')])
def test_untrusted_listener_gets_no_request_bytes(monkeypatch, method, body):
    _untrusted(monkeypatch)
    with FixtureServer(ROUTES) as server:
        with pytest.raises(ServiceError) as err:
            request(
                parse_endpoint(server.origin),
                method,
                "/x",
                body,
                timeout=0.5,
                max_bytes=1024,
            )
        assert err.value.code == "service_untrusted"
        assert server.requests == []


def test_failing_lookup_is_bounded_by_timeout(monkeypatch):
    # The real function fails closed on errors; a False hook is that outcome.
    _untrusted(monkeypatch)
    with FixtureServer(ROUTES) as server:
        start = time.monotonic()
        with pytest.raises(ServiceError) as err:
            request(
                parse_endpoint(server.origin), "GET", "/x", timeout=0.3, max_bytes=1024
            )
        elapsed = time.monotonic() - start
        assert server.requests == []
    assert err.value.code in {"service_untrusted", "timeout"}
    assert elapsed < 1.5


class _Lsof:
    """Stand-in for ``subprocess.run`` that records the lsof argv."""

    def __init__(self, stdout="", returncode=0, error=None):
        self.stdout = stdout
        self.returncode = returncode
        self.error = error
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if self.error:
            raise self.error
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, "")


def _owned(monkeypatch, fake, port=9):
    monkeypatch.setattr(endpoint_policy.subprocess, "run", fake)
    endpoint = parse_endpoint(f"http://127.0.0.1:{port}")
    return endpoint_policy._listener_owned_by_current_user(endpoint, 1.0)


def test_lookup_accepts_own_uid_listener_by_port(monkeypatch):
    fake = _Lsof(f"p123\nu{os.geteuid()}\n")
    assert _owned(monkeypatch, fake, port=4321) is True
    argv, kwargs = fake.calls[0]
    assert "-iTCP:4321" in argv and "-sTCP:LISTEN" in argv  # one targeted lookup
    assert kwargs["timeout"] <= 1.0


def test_lookup_rejects_foreign_uid_listener(monkeypatch):
    foreign = os.geteuid() + 1
    assert _owned(monkeypatch, _Lsof(f"p123\nu{foreign}\n")) is False


def test_lookup_rejects_mixed_owner_listeners(monkeypatch):
    mixed = f"p1\nu{os.geteuid()}\np2\nu{os.geteuid() + 1}\n"
    assert _owned(monkeypatch, _Lsof(mixed)) is False


def test_lookup_rejects_listener_not_found(monkeypatch):
    # lsof exits 1 with empty output when nothing matches (or is not visible).
    assert _owned(monkeypatch, _Lsof("", returncode=1)) is False


@pytest.mark.parametrize(
    "fake",
    [
        _Lsof(error=subprocess.TimeoutExpired("lsof", 1.0)),
        _Lsof(error=FileNotFoundError("lsof")),
        _Lsof("", returncode=2),
        _Lsof("pX\nuNaN\n"),
    ],
    ids=["timeout", "missing-binary", "bad-exit", "bad-output"],
)
def test_lookup_failure_is_unknown_not_trusted(monkeypatch, fake):
    assert _owned(monkeypatch, fake) is None


def test_lookup_never_walks_every_process(monkeypatch):
    import psutil

    def boom(*args, **kwargs):
        raise AssertionError("full process walk")

    monkeypatch.setattr(psutil, "process_iter", boom)
    fake = _Lsof(f"p1\nu{os.geteuid()}\n")
    assert _owned(monkeypatch, fake) is True


def test_foreign_listener_is_refused_without_polling(monkeypatch):
    calls = []

    def lookup(endpoint, timeout):
        calls.append(timeout)
        return False

    monkeypatch.setattr(endpoint_policy, "_listener_owned_by_current_user", lookup)
    with FixtureServer(ROUTES) as server:
        with pytest.raises(ServiceError) as err:
            request(
                parse_endpoint(server.origin), "GET", "/x", timeout=5, max_bytes=1024
            )
        assert server.requests == []
    assert err.value.code == "service_untrusted"
    assert len(calls) == 1


def test_lookup_timeout_is_retried_then_fails_closed(monkeypatch):
    calls = []

    def lookup(endpoint, timeout):
        calls.append(timeout)
        return None

    monkeypatch.setattr(endpoint_policy, "_listener_owned_by_current_user", lookup)
    monkeypatch.setattr(endpoint_policy, "_PEER_VERIFY_SECONDS", 0.2)
    with FixtureServer(ROUTES) as server:
        with pytest.raises(ServiceError) as err:
            request(
                parse_endpoint(server.origin), "GET", "/x", timeout=5, max_bytes=1024
            )
        assert server.requests == []
    assert err.value.code == "service_untrusted"
    assert len(calls) > 1
    assert all(t <= 0.2 for t in calls)


def test_slow_lookup_is_recovered_by_retry(monkeypatch):
    answers = iter([None, None, True])
    monkeypatch.setattr(
        endpoint_policy,
        "_listener_owned_by_current_user",
        lambda endpoint, timeout: next(answers),
    )
    with FixtureServer(ROUTES) as server:
        body = request(
            parse_endpoint(server.origin), "GET", "/x", timeout=5, max_bytes=1024
        )
    assert body == jbytes({"ok": 1})


def test_cancel_during_verification_raises_cancelled(monkeypatch):
    # An unknown lookup result keeps the verifier polling until cancelled.
    monkeypatch.setattr(
        endpoint_policy, "_listener_owned_by_current_user", lambda e, t: None
    )
    cancel = CancelToken()
    with FixtureServer(ROUTES) as server:
        threading.Timer(0.1, cancel.cancel).start()
        start = time.monotonic()
        with pytest.raises(ServiceError) as err:
            request(
                parse_endpoint(server.origin),
                "GET",
                "/x",
                timeout=10,
                max_bytes=1024,
                cancel=cancel,
            )
        assert time.monotonic() - start < 3
        assert server.requests == []
    assert err.value.code == "cancelled"


def test_untrusted_listener_does_not_pin_a_long_generation_timeout(monkeypatch):
    _untrusted(monkeypatch)
    monkeypatch.setattr(endpoint_policy, "_PEER_VERIFY_SECONDS", 0.2)
    with FixtureServer(ROUTES) as server:
        start = time.monotonic()
        with pytest.raises(ServiceError) as err:
            request(
                parse_endpoint(server.origin),
                "POST",
                "/x",
                b"{}",
                timeout=900,
                max_bytes=1024,
            )
        assert time.monotonic() - start < 2
        assert server.requests == []
    assert err.value.code == "service_untrusted"
