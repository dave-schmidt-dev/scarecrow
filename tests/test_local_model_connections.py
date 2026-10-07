"""Loopback policy, contract admission and discovery probes (fixture servers only)."""

import threading
import time

import pytest

from scarecrow.components import connections
from scarecrow.components.connections import ServiceAdapter, parse_connection
from scarecrow.components.endpoint_policy import (
    CancelToken,
    ServiceError,
    parse_endpoint,
    request,
)
from tests._service_fixtures import (
    LMS_MODELS,
    OLLAMA_TAGS,
    FixtureServer,
    jbytes,
    write_contract,
)


@pytest.fixture
def contract(tmp_path, monkeypatch):
    path = tmp_path / "contract.md"
    digest = write_contract(path)
    monkeypatch.setattr(connections, "CONTRACT_PATH", path)
    monkeypatch.setattr(connections, "CONTRACT_SHA256", digest)
    return path


def conn(server, adapter="ollama", model="example-model:latest"):
    return parse_connection(
        {"adapter": adapter, "endpoint": server.origin, "model": model}
    )


@pytest.mark.parametrize(
    "value",
    [
        "http://localhost:11434",
        "http://user:pw@127.0.0.1:11434",
        "http://127.0.0.1:11434/api",
        "http://127.0.0.1:11434/?x=1",
        "http://127.0.0.1:11434#f",
        "https://127.0.0.1:11434",
        "http://127.0.0.2:11434",
        "http://0.0.0.0:11434",
        "http://example.com:11434",
        "http://[::2]:11434",
        "http://127.0.0.1.example.com",
        "http://127.0.0.1:0",
        "http://127.0.0.1:99999",
        "http://127.0.0.1:abc",
        "ftp://127.0.0.1",
        "http://127.0.0.1 ",
        "",
        None,
        7,
    ],
)
def test_policy_rejects_non_literal_loopback(value):
    with pytest.raises(ServiceError) as caught:
        parse_endpoint(value, default_port=11434)
    assert caught.value.code == "endpoint_rejected"


def test_policy_accepts_literal_loopback_and_defaults_port():
    assert parse_endpoint("http://127.0.0.1", default_port=1234).origin == (
        "http://127.0.0.1:1234"
    )
    assert parse_endpoint("http://[::1]:9/", default_port=1).origin == "http://[::1]:9"
    assert parse_connection({"adapter": "lmstudio"}).endpoint.port == 1234
    assert parse_connection({"adapter": "ollama"}).endpoint.port == 11434


@pytest.mark.parametrize(
    "value",
    [
        {"adapter": "openai"},
        {"adapter": "ollama", "api_key": "x"},
        {"endpoint": "http://127.0.0.1:1"},
        {"adapter": "ollama", "model": 3},
        {"adapter": "ollama", "model": " pad"},
        "ollama",
    ],
)
def test_connection_validation_is_explicit(value):
    with pytest.raises(ServiceError):
        parse_connection(value)


def test_contract_fails_closed(tmp_path, contract):
    assert connections.admit_contract() == connections.CONTRACT_SHA256
    for name, data in {
        "missing": None,
        "no-digest": b"just text\n",
        "tampered": contract.read_bytes().replace(b"line two", b"line 2"),
        "wrong-digest": b"abc\ncontent-sha256: " + b"0" * 64 + b"\n",
        "no-newline": contract.read_bytes().rstrip(b"\n"),
    }.items():
        path = tmp_path / name
        if data is not None:
            path.write_bytes(data)
        with pytest.raises(ServiceError) as caught:
            connections.admit_contract(path)
        assert caught.value.code == "contract_unavailable", name


def test_pinned_digest_is_the_task_15_0_value():
    assert connections.CONTRACT_SHA256 == (
        "caf47c57d2526dcf42905cc6acb48f06d2cc20ebdf578b0bb23713a293271f1d"
    )
    # Without the accepted bytes in docs/, adapters are unavailable.
    if not connections.CONTRACT_PATH.exists():
        with pytest.raises(ServiceError):
            connections.probe(parse_connection({"adapter": "ollama"}))
    else:
        assert connections.admit_contract() == connections.CONTRACT_SHA256


def test_probe_unavailable_without_contract_sends_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(connections, "CONTRACT_PATH", tmp_path / "absent.md")
    with FixtureServer({}) as server, pytest.raises(ServiceError) as caught:
        connections.probe(conn(server))
    assert caught.value.code == "contract_unavailable"
    assert server.requests == []


def test_ollama_probe_is_get_only_without_body_or_credentials(contract):
    routes = {
        ("GET", "/api/version"): jbytes({"version": "0.0.0-fixture"}),
        ("GET", "/api/tags"): jbytes(OLLAMA_TAGS),
    }
    with FixtureServer(routes) as server:
        result = connections.probe(conn(server))
    assert [(r["method"], r["path"]) for r in server.requests] == [
        ("GET", "/api/version"),
        ("GET", "/api/tags"),
    ]
    for seen in server.requests:
        assert seen["body"] == b"" and "Authorization" not in seen["headers"]
    assert result.version == "0.0.0-fixture"
    model = result.models[0]
    assert (model.name, model.quantization, model.parameter_size) == (
        "example-model:latest",
        "Q4_K_M",
        "7B",
    )
    # Truthful: Ollama discovery does not report context or load state.
    assert model.context_length is None and model.loaded is None
    assert "repeat_penalty" in result.to_payload()["unsupported"]


def test_lmstudio_probe_reports_llm_only_with_context(contract):
    with FixtureServer({("GET", "/api/v1/models"): jbytes(LMS_MODELS)}) as server:
        result = connections.probe(
            conn(server, "lmstudio", "example-pub/example-model")
        )
    assert [m.name for m in result.models] == ["example-pub/example-model"]
    model = result.models[0]
    assert (model.loaded, model.context_length, model.max_context_length) == (
        True,
        8192,
        32768,
    )
    assert result.version is None
    assert server.requests[0]["body"] == b""


@pytest.mark.parametrize(
    "tags",
    [
        b"not json",
        b"[]",
        jbytes({"models": "x"}),
        jbytes({"models": [1]}),
        jbytes({"models": [{"name": ""}]}),
        b"\xff\xfe",
    ],
)
def test_malformed_discovery_is_rejected(contract, tags):
    routes = {
        ("GET", "/api/version"): jbytes({"version": "1"}),
        ("GET", "/api/tags"): tags,
    }
    with FixtureServer(routes) as server, pytest.raises(ServiceError) as caught:
        connections.probe(conn(server))
    assert caught.value.code == "malformed_response"


def test_model_list_is_bounded(contract):
    many = {"models": [{"name": f"m{i}"} for i in range(connections.MAX_MODELS + 5)]}
    routes = {
        ("GET", "/api/version"): jbytes({"version": "1"}),
        ("GET", "/api/tags"): jbytes(many),
    }
    with FixtureServer(routes) as server:
        result = connections.probe(conn(server))
    assert len(result.models) == connections.MAX_MODELS and result.truncated


def test_redirect_is_never_followed(contract):
    with FixtureServer({}) as target:
        redirect = {
            "status": 302,
            "headers": {"Location": f"{target.origin}/api/version"},
        }
        with (
            FixtureServer({("GET", "/api/version"): redirect}) as server,
            pytest.raises(ServiceError) as caught,
        ):
            connections.probe(conn(server))
    assert caught.value.code == "redirect_rejected"
    assert target.requests == []


def test_auth_required_is_reported_not_retried(contract):
    routes = {("GET", "/api/v1/models"): {"status": 401, "body": b"secret-body"}}
    with FixtureServer(routes) as server, pytest.raises(ServiceError) as caught:
        connections.probe(conn(server, "lmstudio", "m"))
    assert caught.value.code == "authentication_required"
    assert "secret-body" not in str(caught.value)
    assert len(server.requests) == 1


def test_environment_proxies_are_ignored(contract, monkeypatch):
    with FixtureServer({}) as proxy:
        for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
            monkeypatch.setenv(name, proxy.origin)
        routes = {
            ("GET", "/api/version"): jbytes({"version": "1"}),
            ("GET", "/api/tags"): jbytes(OLLAMA_TAGS),
        }
        with FixtureServer(routes) as server:
            connections.probe(conn(server))
    assert proxy.requests == []


def test_service_loss_and_unavailable_are_distinct(contract):
    with FixtureServer({("GET", "/x"): {"drop": True}}) as server:
        endpoint = parse_endpoint(server.origin)
        with pytest.raises(ServiceError) as lost:
            request(endpoint, "GET", "/x", timeout=2, max_bytes=100)
        assert lost.value.code == "service_lost"
        with pytest.raises(ServiceError) as partial:
            server.routes[("GET", "/x")] = {"body": b"{}", "partial": True}
            request(endpoint, "GET", "/x", timeout=2, max_bytes=100)
        assert partial.value.code == "service_lost"
    with pytest.raises(ServiceError) as gone:
        request(endpoint, "GET", "/x", timeout=2, max_bytes=100)
    assert gone.value.code == "service_unavailable"


def test_finite_timeout_and_cancel_bound_a_hung_server():
    with FixtureServer({("GET", "/x"): {"hang": True}}) as server:
        endpoint = parse_endpoint(server.origin)
        started = time.monotonic()
        with pytest.raises(ServiceError) as caught:
            request(endpoint, "GET", "/x", timeout=0.3, max_bytes=100)
        assert caught.value.code == "timeout" and time.monotonic() - started < 3
        cancel = CancelToken()
        threading.Timer(0.2, cancel.cancel).start()
        started = time.monotonic()
        with pytest.raises(ServiceError) as caught:
            request(endpoint, "GET", "/x", timeout=20, max_bytes=100, cancel=cancel)
        assert caught.value.code == "cancelled" and time.monotonic() - started < 3
        with pytest.raises(ServiceError) as pre:
            request(endpoint, "GET", "/x", timeout=1, max_bytes=100, cancel=cancel)
        assert pre.value.code == "cancelled"


def test_oversized_response_is_capped():
    with (
        FixtureServer({("GET", "/x"): b"x" * 5000}) as server,
        pytest.raises(ServiceError) as caught,
    ):
        request(parse_endpoint(server.origin), "GET", "/x", timeout=2, max_bytes=100)
    assert caught.value.code == "response_too_large"


def test_adapter_enum_is_closed():
    assert {a.value for a in ServiceAdapter} == {"ollama", "lmstudio"}
