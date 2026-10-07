"""Connection settings, component commands and snapshots over the bridge/runtime."""

import json
import threading
import time
from queue import Queue

import pytest

from scarecrow import config
from scarecrow.components import connections
from scarecrow.components.endpoint_policy import ServiceError
from scarecrow.components.settings_store import SettingsStore
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import RuntimeErrorCode
from tests._service_fixtures import (
    OLLAMA_TAGS,
    FixtureServer,
    jbytes,
    write_contract,
)


@pytest.fixture(autouse=True)
def contract(tmp_path, monkeypatch):
    path = tmp_path / "contract.md"
    monkeypatch.setattr(connections, "CONTRACT_PATH", path)
    monkeypatch.setattr(connections, "CONTRACT_SHA256", write_contract(path))


@pytest.fixture
def runtime(tmp_path):
    store = SettingsStore(project_root=tmp_path, state_root=tmp_path / ".state")
    owner = RuntimeCoordinator(
        component_settings_store=store, recordings_root=tmp_path / "recordings"
    )
    yield owner
    owner.shutdown()
    if owner._components_thread:
        owner._components_thread.join(1)
        assert not owner._components_thread.is_alive()


def settings_cmd(runtime, generation, **payload):
    return runtime.dispatch(
        {
            "command": "component_settings",
            "request_id": f"conn-{generation}",
            "payload": {"generation": generation, "deadline": 3, **payload},
        }
    )


def routes():
    return {
        ("GET", "/api/version"): jbytes({"version": "0.0.0-fixture"}),
        ("GET", "/api/tags"): jbytes(OLLAMA_TAGS),
    }


def test_default_is_embedded_and_nothing_is_saved_by_reads(runtime, tmp_path):
    result = settings_cmd(runtime, 1, connection_action="read")
    state = result.payload["service_connection"]
    assert result.ok and state["status"] == "unchanged" and state["connection"] is None
    assert state["revision"] == 0 and state["probe"] is None
    assert not (tmp_path / ".state" / "service-connection.json").exists()
    assert config.Config().SUMMARIZER_BACKEND == "gguf"
    assert config.Config().SUMMARIZER_SERVICE_MODEL == ""


def test_save_is_cas_validated_and_never_contacts_the_service(runtime):
    with FixtureServer(routes()) as server:
        connection = {"adapter": "ollama", "endpoint": server.origin, "model": "m"}
        saved = settings_cmd(
            runtime,
            1,
            connection_action="save",
            connection=connection,
            expected_connection_revision=0,
        ).payload["service_connection"]
        assert (saved["status"], saved["revision"]) == ("saved", 1)
        assert saved["connection"]["endpoint"] == server.origin
        stale = settings_cmd(
            runtime,
            2,
            connection_action="save",
            connection=None,
            expected_connection_revision=0,
        ).payload["service_connection"]
        assert stale["status"] == "stale" and stale["connection"] is not None
        assert server.requests == []
        cleared = settings_cmd(
            runtime,
            3,
            connection_action="save",
            connection=None,
            expected_connection_revision=1,
        ).payload["service_connection"]
        assert cleared["status"] == "saved" and cleared["connection"] is None


@pytest.mark.parametrize(
    "payload",
    [
        {"connection_action": "save", "connection": {"adapter": "ollama"}},
        {"connection_action": "bogus"},
        {
            "connection_action": "probe",
            "connection": {"adapter": "ollama", "endpoint": "http://10.0.0.5:1"},
        },
        {
            "connection_action": "probe",
            "connection": {"adapter": "ollama", "endpoint": "http://u:p@127.0.0.1:1"},
        },
        {"connection_action": "read", "connection": {"adapter": "x"}},
        {"connection_action": "read", "extra": 1},
        {"connection_action": "read", "template_action": "read"},
    ],
)
def test_invalid_requests_are_rejected_before_any_work(runtime, tmp_path, payload):
    result = settings_cmd(runtime, 1, **payload)
    assert result.error_code == RuntimeErrorCode.INVALID_COMMAND
    assert not (tmp_path / ".state").exists()


def test_probe_reports_models_through_the_same_python_service(runtime):
    with FixtureServer(routes()) as server:
        result = settings_cmd(
            runtime,
            1,
            connection_action="probe",
            connection={"adapter": "ollama", "endpoint": server.origin},
        )
    state = result.payload["service_connection"]
    assert state["status"] == "probed" and state["connection"] is None
    assert state["probe"]["models"][0]["name"] == "example-model:latest"
    assert state["probe"]["contract_sha256"] == connections.CONTRACT_SHA256
    assert all(r["method"] == "GET" and r["body"] == b"" for r in server.requests)


def test_probe_failures_are_bounded_protocol_errors(runtime, monkeypatch, tmp_path):
    with FixtureServer({("GET", "/api/version"): b"garbage"}) as server:
        payload = {"adapter": "ollama", "endpoint": server.origin}
        bad = settings_cmd(runtime, 1, connection_action="probe", connection=payload)
        assert bad.ok
        assert bad.payload["service_connection"]["code"] == "malformed_response"
    gone = settings_cmd(runtime, 2, connection_action="probe", connection=payload)
    assert gone.payload["service_connection"]["code"] == "service_unavailable"
    nothing = settings_cmd(runtime, 3, connection_action="probe")
    assert nothing.payload["service_connection"]["code"] == "no_connection"
    monkeypatch.setattr(connections, "CONTRACT_PATH", tmp_path / "absent.md")
    unadmitted = settings_cmd(runtime, 4, connection_action="probe", connection=payload)
    assert unadmitted.payload["service_connection"]["code"] == "contract_unavailable"


def test_stale_and_out_of_order_generations_are_rejected(runtime):
    assert settings_cmd(runtime, 5, connection_action="read").ok
    assert settings_cmd(runtime, 4, connection_action="read").error_code == (
        RuntimeErrorCode.STALE
    )
    duplicate = runtime.dispatch(
        {
            "command": "component_settings",
            "request_id": "conn-5",
            "payload": {"generation": 6, "connection_action": "read"},
        }
    )
    assert duplicate.error_code == RuntimeErrorCode.STALE


def test_hung_service_is_bounded_and_capture_commands_stay_live(runtime):
    with FixtureServer({("GET", "/api/version"): {"hang": True}}) as server:
        connection = {"adapter": "ollama", "endpoint": server.origin}
        results = []
        thread = threading.Thread(
            target=lambda: results.append(
                runtime.dispatch(
                    {
                        "command": "component_settings",
                        "request_id": "conn-hang",
                        "payload": {
                            "generation": 1,
                            "deadline": 0.6,
                            "connection_action": "probe",
                            "connection": connection,
                        },
                    }
                )
            )
        )
        started = time.monotonic()
        thread.start()
        time.sleep(0.15)
        probe_start = time.monotonic()
        assert runtime.dispatch({"command": "status", "request_id": "s-1"}).ok
        assert time.monotonic() - probe_start < 0.5  # capture lane not blocked
        thread.join(5)
        assert not thread.is_alive() and time.monotonic() - started < 4
    # The probe's own bound fires just inside the command deadline.
    assert results[0].ok
    assert results[0].payload["service_connection"]["code"] == "timeout"


def test_store_rejects_hand_edited_connection_files(tmp_path):
    store = SettingsStore(project_root=tmp_path, state_root=tmp_path / ".state")
    store.save_connection({"adapter": "lmstudio", "model": "m"}, expected_revision=0)
    path = store.connection_path
    for bad in (
        {
            "revision": 1,
            "connection": {"adapter": "ollama", "endpoint": "http://evil.example"},
        },
        {"revision": 1, "connection": {"adapter": "ollama", "api_key": "x"}},
        {"revision": -1, "connection": None},
    ):
        path.write_text(json.dumps(bad))
        with pytest.raises((ServiceError, ValueError)):
            store.connection_snapshot()


def test_bridge_handler_routes_connection_commands_to_the_same_service(
    runtime, tmp_path
):
    from scarecrow.native_bridge import NativeBridgeServer, decode_frame, encode_frame

    frames = Queue()

    class Writer:
        def send(self, message, **kwargs):
            frames.put(decode_frame(encode_frame(message)))
            return True

        def close(self):
            pass

        def runs_on_current_thread(self):
            return False

    server = NativeBridgeServer(tmp_path / "unused.sock", runtime=runtime)
    server._writer = Writer()
    try:
        with FixtureServer(routes()) as fixture:
            frame = {
                "command": "component_settings",
                "request_id": "bridge-conn-1",
                "protocol": "scarecrow.native.bridge",
                "version": 1,
                "type": "command",
                "payload": {
                    "generation": 1,
                    "deadline": 3,
                    "connection_action": "probe",
                    "connection": {"adapter": "ollama", "endpoint": fixture.origin},
                },
            }
            assert server._handle_frame(decode_frame(encode_frame(frame)))
            for _ in range(20):
                reply = frames.get(timeout=3)
                if reply.get("request_id") == "bridge-conn-1":
                    break
            else:
                raise AssertionError("missing connection reply")
        assert reply["ok"] and reply["command"] == "component_settings"
        assert reply["payload"]["service_connection"]["status"] == "probed"
    finally:
        server.close()
