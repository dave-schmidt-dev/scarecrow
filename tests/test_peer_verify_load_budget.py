"""Exercise slow listener verification through the fixture HTTP transport."""

import os
import subprocess
import time

import pytest

from scarecrow.components import endpoint_policy
from tests._service_fixtures import FixtureServer


def _slow_lsof(monkeypatch, uid, delay=0.6):
    completed = []

    def run(argv, *, timeout, **kwargs):
        assert argv[0] == "/usr/sbin/lsof" and "-Fpu" in argv
        time.sleep(min(delay, timeout))
        if delay > timeout:
            raise subprocess.TimeoutExpired(argv, timeout)
        completed.append(uid)
        return subprocess.CompletedProcess(argv, 0, f"p123\nu{uid}\n", "")

    monkeypatch.setattr(endpoint_policy.subprocess, "run", run)
    return completed


def _request(server, timeout):
    return endpoint_policy.request(
        endpoint_policy.parse_endpoint(server.origin),
        "GET",
        "/probe",
        timeout=timeout,
        max_bytes=64,
    )


def test_slow_owned_lookup_outlasts_short_request(monkeypatch):
    uid = os.geteuid()
    completed = _slow_lsof(monkeypatch, uid)
    with FixtureServer({("GET", "/probe"): b"ok"}) as server:
        try:
            assert _request(server, 0.3) == b"ok"
        except endpoint_policy.ServiceError as exc:
            # The HTTP deadline can still fire after ownership is established.
            if exc.code != "timeout":
                raise
    assert completed == [uid]


def test_slow_foreign_lookup_refuses_request(monkeypatch):
    foreign = os.geteuid() + 1
    completed = _slow_lsof(monkeypatch, foreign)
    with FixtureServer({}) as server:
        with pytest.raises(endpoint_policy.ServiceError) as caught:
            _request(server, 5)
        assert caught.value.code == "service_untrusted"
        assert completed == [foreign]
        assert server.requests == []


def test_hung_lookup_exhausts_budget_and_refuses_request(monkeypatch):
    budget = 0.3
    monkeypatch.setattr(endpoint_policy, "_PEER_VERIFY_SECONDS", budget)
    attempts = []

    def hung_run(argv, *, timeout, **kwargs):
        assert 0 < timeout <= budget
        attempts.append(timeout)
        time.sleep(timeout + 0.01)
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(endpoint_policy.subprocess, "run", hung_run)
    with FixtureServer({}) as server:
        with pytest.raises(endpoint_policy.ServiceError) as caught:
            _request(server, 0.3)
        assert caught.value.code == "service_untrusted"
        assert attempts
        assert server.requests == []
