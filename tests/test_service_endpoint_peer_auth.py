"""Peer ownership verification before any request byte (fixture servers only)."""

import os
import threading
import time
from types import SimpleNamespace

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
        endpoint_policy, "_peer_owned_by_current_user", lambda local, endpoint: False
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


def test_real_lookup_fails_closed_on_psutil_error(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("psutil broke")

    monkeypatch.setattr(endpoint_policy.psutil, "process_iter", boom)
    endpoint = parse_endpoint("http://127.0.0.1:9")
    assert (
        endpoint_policy._peer_owned_by_current_user(("127.0.0.1", 1), endpoint) is False
    )


def test_one_unreadable_process_does_not_hide_the_listener(monkeypatch):
    class Conn:
        laddr = ("127.0.0.1", 9)
        raddr = ("127.0.0.1", 1)

    class Proc:
        def __init__(self, error=None):
            self.info = {"uids": SimpleNamespace(effective=os.geteuid())}
            self._error = error

        def net_connections(self, kind):
            if self._error:
                raise self._error
            return [Conn()]

    procs = [Proc(RuntimeError("proc_pidinfo failed")), Proc()]
    monkeypatch.setattr(
        endpoint_policy.psutil, "process_iter", lambda attrs: iter(procs)
    )
    endpoint = parse_endpoint("http://127.0.0.1:9")
    assert endpoint_policy._peer_owned_by_current_user(("127.0.0.1", 1), endpoint)
    procs.pop()
    assert not endpoint_policy._peer_owned_by_current_user(("127.0.0.1", 1), endpoint)


def test_cancel_during_verification_raises_cancelled(monkeypatch):
    _untrusted(monkeypatch)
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
