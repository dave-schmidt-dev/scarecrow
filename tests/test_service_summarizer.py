"""Service summarizer backends against fixture servers (no real service)."""

import json
import threading
import time

import pytest

from scarecrow import config
from scarecrow.components import connections
from scarecrow.components.connections import parse_connection
from scarecrow.components.endpoint_policy import ServiceError
from scarecrow.components.settings_store import SettingsStore
from scarecrow.summarizer import backends
from scarecrow.summarizer.backends import GenerationSettings, _create_backend
from scarecrow.summarizer.service_backends import ServiceBackend
from tests._service_fixtures import (
    LMS_CHAT,
    LMS_MODELS,
    OLLAMA_CHAT,
    OLLAMA_TAGS,
    FixtureServer,
    jbytes,
    write_contract,
)

GEN = GenerationSettings(512, temperature=0.2, retry_temperature=0.05)


@pytest.fixture(autouse=True)
def contract(tmp_path, monkeypatch):
    path = tmp_path / "contract.md"
    monkeypatch.setattr(connections, "CONTRACT_PATH", path)
    monkeypatch.setattr(connections, "CONTRACT_SHA256", write_contract(path))


def ollama_routes(chat=None):
    return {
        ("GET", "/api/version"): jbytes({"version": "0.0.0-fixture"}),
        ("GET", "/api/tags"): jbytes(OLLAMA_TAGS),
        ("POST", "/api/chat"): jbytes(chat or OLLAMA_CHAT),
    }


def lms_routes(chat=None, models=None):
    return {
        ("GET", "/api/v1/models"): jbytes(models or LMS_MODELS),
        ("POST", "/api/v1/chat"): jbytes(chat or LMS_CHAT),
    }


def backend(server, adapter="ollama", ctx=8192, **kw):
    model = (
        "example-model:latest" if adapter == "ollama" else "example-pub/example-model"
    )
    connection = parse_connection(
        {"adapter": adapter, "endpoint": server.origin, "model": model}
    )
    return ServiceBackend(connection, ctx, GEN, **kw)


def posts(server):
    return [r for r in server.requests if r["method"] == "POST"]


def test_ollama_request_matches_contract_and_is_non_streaming():
    with FixtureServer(ollama_routes()) as server:
        be = backend(server)
        be.load()
        assert posts(server) == []  # model-list probes carry no transcript
        text, tokens = be.generate("SYS", "TRANSCRIPT")
    body = json.loads(posts(server)[0]["body"])
    assert body == {
        "model": "example-model:latest",
        "messages": [
            {"role": "system", "content": "SYS"},
            {"role": "user", "content": "TRANSCRIPT"},
        ],
        "stream": False,
        "options": {"num_ctx": 8192, "temperature": 0.2, "top_k": 40, "top_p": 0.95},
    }
    assert "Authorization" not in posts(server)[0]["headers"]
    assert text.startswith("## Summary") and tokens == 17
    assert be.footer_info == "ollama ctx 8192"
    # Unsupported settings are explicit, never sent.
    assert be.attempts[0].unsupported_settings == (
        "repeat_penalty",
        "output_budget_request",
    )


def test_lmstudio_request_is_stateless_and_ignores_reasoning():
    with FixtureServer(lms_routes()) as server:
        be = backend(server, "lmstudio")
        be.load()
        text, tokens = be.generate("SYS", "TRANSCRIPT")
    body = json.loads(posts(server)[0]["body"])
    assert body["store"] is False and body["stream"] is False
    assert "previous_response_id" not in body and "reasoning" not in body
    assert body["input"] == "TRANSCRIPT" and body["system_prompt"] == "SYS"
    assert body["context_length"] == 8192 and body["max_output_tokens"] == 512
    assert "hidden" not in text and tokens == 17
    assert be.attempts[0].unsupported_settings == ()


def test_every_attempt_has_an_immutable_snapshot():
    empty = dict(OLLAMA_CHAT, message={"role": "assistant", "content": "no heading"})
    with FixtureServer(ollama_routes(empty)) as server:
        be = backend(server)
        be.load()
        text, _ = be.generate("SYS", "SECRETTRANSCRIPT")
    assert text == backends._REASONING_ONLY_PLACEHOLDER
    snaps = be.attempts
    assert [s.attempt for s in snaps] == [1, 2]
    assert [s.temperature for s in snaps] == [0.2, 0.05]
    assert snaps[0].body_sha256 != snaps[1].body_sha256
    for snap, seen in zip(snaps, posts(server), strict=True):
        assert snap.body == seen["body"]
        assert snap.contract_sha256 == connections.CONTRACT_SHA256
    with pytest.raises(AttributeError):
        snaps[0].model = "other"
    assert "SECRETTRANSCRIPT" not in repr(snaps[0])


def test_snapshot_is_independent_of_later_configuration(monkeypatch):
    with FixtureServer(ollama_routes()) as server:
        be = backend(server)
        be.load()
        be.generate("SYS", "T")
        first = be.attempts[0]
        monkeypatch.setattr(config, "SUMMARIZER_SERVICE_MODEL", "changed")
        be.generate("SYS", "T")
    assert be.attempts[0] is first and be.attempts[1].model == "example-model:latest"


def test_missing_model_and_context_limits_are_refused():
    with FixtureServer(ollama_routes()) as server:
        connection = parse_connection(
            {"adapter": "ollama", "endpoint": server.origin, "model": "absent"}
        )
        with pytest.raises(ServiceError) as caught:
            ServiceBackend(connection, 8192, GEN).load()
        assert caught.value.code == "model_unavailable"
        be = backend(server, ctx=1024)
        be.load()
        with pytest.raises(ServiceError) as caught:
            be.generate("S", "x" * 5000)  # prompt + 512 budget exceeds 1024
        assert caught.value.code == "context_exceeded"
        assert posts(server) == []
    with FixtureServer(lms_routes()) as server:
        # No loaded context -> requested context must not exceed the model maximum.
        models = json.loads(jbytes(LMS_MODELS))
        models["models"][0]["loaded_instances"] = []
        server.routes[("GET", "/api/v1/models")] = jbytes(models)
        with pytest.raises(ServiceError) as caught:
            backend(server, "lmstudio", ctx=65536).load()
        assert caught.value.code == "context_unsupported"
        # A loaded instance's context wins over the requested one.
        server.routes[("GET", "/api/v1/models")] = jbytes(LMS_MODELS)
        be = backend(server, "lmstudio", ctx=16384)
        be.load()
        assert be.footer_info == "lmstudio ctx 8192"


def test_generate_requires_explicit_load_and_a_model():
    with FixtureServer(ollama_routes()) as server:
        with pytest.raises(ServiceError) as caught:
            backend(server).generate("S", "T")
        assert caught.value.code == "not_loaded" and server.requests == []
    with pytest.raises(ServiceError):
        ServiceBackend(parse_connection({"adapter": "ollama"}), 4096, GEN)


@pytest.mark.parametrize(
    ("adapter", "bad", "code"),
    [
        ("ollama", b"not json", "malformed_response"),
        (
            "ollama",
            jbytes({"done": False, "message": {"content": "x"}}),
            "malformed_response",
        ),
        ("ollama", jbytes({"error": "boom"}), "service_error"),
        (
            "ollama",
            jbytes(dict(OLLAMA_CHAT, prompt_eval_count=8192)),
            "context_exceeded",
        ),
        (
            "ollama",
            jbytes(dict(OLLAMA_CHAT, eval_count=9999)),
            "output_budget_exceeded",
        ),
        (
            "ollama",
            jbytes(dict(OLLAMA_CHAT, done_reason="length")),
            "truncated_output",
        ),
        (
            "lmstudio",
            jbytes(
                dict(LMS_CHAT, stats={"input_tokens": 12, "total_output_tokens": 512})
            ),
            "truncated_output",
        ),
        ("lmstudio", jbytes({"output": "x"}), "malformed_response"),
        (
            "lmstudio",
            jbytes({"output": [{"type": "tool_call"}]}),
            "unsupported_response",
        ),
        ("lmstudio", jbytes({"output": [{"type": "weird"}]}), "malformed_response"),
        ("lmstudio", b"[]", "malformed_response"),
    ],
)
def test_malformed_responses_fail_closed(adapter, bad, code):
    routes = ollama_routes() if adapter == "ollama" else lms_routes()
    with FixtureServer(routes) as server:
        be = backend(server, adapter)
        be.load()
        server.routes[
            ("POST", "/api/chat" if adapter == "ollama" else "/api/v1/chat")
        ] = bad
        with pytest.raises(ServiceError) as caught:
            be.generate("S", "T")
    assert caught.value.code == code
    assert len(posts(server)) == 1  # no hidden retry on protocol failure


def test_http_failure_has_no_remote_fallback_or_retry():
    with FixtureServer(ollama_routes()) as server:
        be = backend(server)
        be.load()
        server.routes[("POST", "/api/chat")] = {"status": 500, "body": b"{}"}
        with pytest.raises(ServiceError) as caught:
            be.generate("S", "T")
    assert caught.value.code == "http_error" and len(posts(server)) == 1


def test_timeout_cancel_and_service_loss_during_generation():
    with FixtureServer(ollama_routes()) as server:
        be = backend(server, timeout=0.4)
        be.load()
        server.routes[("POST", "/api/chat")] = {"hang": True}
        started = time.monotonic()
        with pytest.raises(ServiceError) as caught:
            be.generate("S", "T")
        assert caught.value.code == "timeout" and time.monotonic() - started < 3
    with FixtureServer(ollama_routes()) as server:
        be = backend(server)
        be.load()
        server.routes[("POST", "/api/chat")] = {"hang": True}
        threading.Timer(0.2, be.cancel).start()
        with pytest.raises(ServiceError) as caught:
            be.generate("S", "T")
        assert caught.value.code == "cancelled"
        with pytest.raises(ServiceError):
            be.generate("S", "T")  # a cancelled backend stays cancelled
    with FixtureServer(ollama_routes()) as server:
        be = backend(server)
        be.load()
        server.routes[("POST", "/api/chat")] = {"drop": True}
        with pytest.raises(ServiceError) as caught:
            be.generate("S", "T")
        assert caught.value.code == "service_lost"


@pytest.fixture
def store(tmp_path, monkeypatch):
    """Point the factory's default settings store at an isolated root."""
    state = tmp_path / ".state" / "components"
    monkeypatch.setenv("SCARECROW_COMPONENT_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("SCARECROW_COMPONENT_STATE_ROOT", str(state))
    return SettingsStore(project_root=tmp_path, state_root=state)


def test_factory_is_explicit_and_embedded_default_unchanged(monkeypatch, store):
    assert config.Config().SUMMARIZER_BACKEND == "gguf"
    monkeypatch.setattr(config, "SUMMARIZER_SERVICE_ENDPOINT", None, raising=False)
    monkeypatch.setattr(config, "SUMMARIZER_SERVICE_MODEL", "", raising=False)
    with pytest.raises(ServiceError):  # no configured model: unavailable, no fallback
        _create_backend("ollama", ctx_size=4096)
    monkeypatch.setattr(config, "SUMMARIZER_SERVICE_MODEL", "m", raising=False)
    be = _create_backend("lmstudio", ctx_size=4096)
    assert isinstance(be, backends.ServiceBackend)
    assert be.connection.endpoint.origin == "http://127.0.0.1:1234"
    with pytest.raises(ValueError):
        _create_backend("ollama", model="gemma", ctx_size=4096)
    with pytest.raises(ServiceError):
        _create_backend("ollama", ctx_size=None)


def test_factory_uses_the_saved_connection_over_env(monkeypatch, store):
    monkeypatch.setattr(config, "SUMMARIZER_SERVICE_ENDPOINT", None, raising=False)
    monkeypatch.setattr(config, "SUMMARIZER_SERVICE_MODEL", "env-model", raising=False)
    saved = {"adapter": "ollama", "endpoint": "http://127.0.0.1:9", "model": "saved"}
    store.save_connection(saved, expected_revision=0)
    be = _create_backend("ollama", ctx_size=4096)
    assert be.connection.to_payload() == saved
    # Another adapter's saved connection does not apply: env stays the fallback.
    be = _create_backend("lmstudio", ctx_size=4096)
    assert be.connection.model == "env-model"


def test_saved_connection_rejected_by_policy_is_not_used(monkeypatch, store):
    monkeypatch.setattr(config, "SUMMARIZER_SERVICE_MODEL", "env-model", raising=False)
    store.root.mkdir(parents=True)
    bad = {"adapter": "ollama", "endpoint": "http://10.0.0.5:11434", "model": "m"}
    store.connection_path.write_text(
        json.dumps({"schema": 1, "revision": 1, "connection": bad})
    )
    with pytest.raises(ServiceError) as caught:  # fails closed, no env fallback
        _create_backend("ollama", ctx_size=4096)
    assert caught.value.code == "endpoint_rejected"
    store.connection_path.write_text(
        json.dumps({"schema": 1, "revision": 2, "connection": {"adapter": "ollama"}})
    )
    with pytest.raises(ServiceError) as caught:  # a saved model is required
        _create_backend("ollama", ctx_size=4096)
    assert caught.value.code == "invalid_connection"
