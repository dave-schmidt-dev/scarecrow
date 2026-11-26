"""Synthetic coordinator/transport regressions; no hardware or model access."""

import asyncio
import hashlib
import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from scarecrow.components import (
    ComponentInventory,
    ComponentRole,
    Evidence,
    Identity,
    Observation,
    ReadinessService,
    ReadinessState,
)
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import RuntimeErrorCode
from tests.helpers import suite_test_files


class Probe:
    def __init__(self):
        self.calls = []

    async def observe(self, role):
        self.calls.append(role)
        return Observation(
            role,
            ReadinessState.LOADED,
            100,
            "synthetic status",
            asset=Evidence(Identity("asset-B"), "synthetic hash", 100),
            runtime=Evidence(Identity("runtime-C"), "synthetic receipt", 100),
        )


def command(name="component_status", generation=1, request_id="components-1", **kw):
    return {
        "command": name,
        "request_id": request_id,
        "payload": {"generation": generation, "deadline": 0.1, **kw},
    }


@pytest.fixture
def runtime(tmp_path):
    service = ReadinessService(
        ComponentInventory({ComponentRole.TRANSCRIPTION: Identity("configured-A")}),
        Probe(),
        deadline=0.03,
        clock=lambda: 100,
    )
    owner = RuntimeCoordinator(readiness_service=service, recordings_root=tmp_path)
    yield owner
    owner.shutdown()
    if owner._components_thread:
        owner._components_thread.join(timeout=1)
        assert not owner._components_thread.is_alive()


def test_same_service_and_original_four_role_evidence(runtime):
    service = runtime.readiness_service
    response = runtime.dispatch(command())
    assert response.ok
    assert runtime.readiness_service is service
    assert response.request_id == "components-1"
    assert response.payload["request_id"] == response.request_id
    assert response.payload["generation"] == 1
    rows = response.payload["rows"]
    assert [row["role"] for row in rows] == list(ComponentRole)
    assert rows[0]["configured"]["model_id"] == "configured-A"
    assert rows[0]["observation"]["asset"]["identity"]["model_id"] == "asset-B"
    assert rows[0]["observation"]["runtime"]["identity"]["model_id"] == "runtime-C"
    assert all(row["state"] == "loaded" for row in rows)
    assert len(json.dumps(response.to_message())) < 65536
    cached = runtime.dispatch(command("component_list", 1, "list-1"))
    assert cached.ok
    assert len(service.probe.calls) == 4


def test_uninjected_service_remains_unknown_without_defaults(tmp_path):
    owner = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        response = owner.dispatch(command("component_list", 0))
        assert response.ok
        assert all(
            row["configured"] is None
            and row["observation"] is None
            and row["state"] == "unknown"
            for row in response.payload["rows"]
        )
        assert owner._components_thread is None
    finally:
        owner.shutdown()


@pytest.mark.parametrize(
    "payload",
    [
        {"generation": True},
        {"generation": -1},
        {"generation": "1"},
        {"generation": 2**53},
        {"generation": 1, "deadline": float("nan")},
        {"generation": 1, "deadline": 0},
        {"generation": 1, "deadline": 31},
        {"generation": 1, "deadline": True},
        {"generation": 1, "load": True},
    ],
)
def test_malformed_requests_never_enter_capture_lane(runtime, payload):
    result = runtime.dispatch({"command": "component_status", "payload": payload})
    assert result.error_code == RuntimeErrorCode.INVALID_COMMAND
    assert runtime.lifecycle.active is None
    assert runtime.dispatch({"command": "start"}).ok
    assert runtime.dispatch({"command": "pause"}).ok


def test_stale_generation_and_reused_request_ids_fail_closed(runtime):
    assert runtime.dispatch(command()).ok
    for stale in (command(), command(generation=0), command(generation=2)):
        assert runtime.dispatch(stale).error_code == RuntimeErrorCode.STALE
    assert runtime.dispatch(command(generation=2, request_id="components-2")).ok
    assert (
        runtime.dispatch(command("component_list", 1, "old-list")).error_code
        == RuntimeErrorCode.STALE
    )


def test_superseded_and_timed_out_work_does_not_block_capture(runtime):
    started = threading.Event()
    release = threading.Event()

    class ResistantProbe:
        async def observe(self, role):
            started.set()
            while not release.is_set():
                try:
                    await asyncio.sleep(0.002)
                except asyncio.CancelledError:
                    continue
            return await Probe().observe(role)

    runtime.readiness_service.probe = ResistantProbe()
    first = runtime.dispatch_operation(command(), deadline=0.15)
    assert started.wait(1)
    newer = runtime.dispatch_operation(command(generation=2, request_id="newer"))
    assert newer.wait(1).result.ok
    assert all(
        row["state"] == "timeout" for row in newer.wait(1).result.payload["rows"]
    )
    assert runtime.dispatch({"command": "start"}).ok
    assert runtime.dispatch({"command": "pause"}).ok
    try:
        old = first.wait(1).result
        assert old.error_code == RuntimeErrorCode.STALE
        assert runtime.readiness_service.outstanding_count == 4
        for generation in range(3, 15):
            assert runtime.dispatch(
                command(generation=generation, request_id=str(generation))
            ).ok
        assert runtime.readiness_service.outstanding_count == 4
    finally:
        release.set()
    limit = time.monotonic() + 1
    while runtime.readiness_service.outstanding_count and time.monotonic() < limit:
        time.sleep(0.002)
    assert all(row.loaded_identity is None for row in runtime.readiness_service.rows)


def test_transport_deadline_bounds_even_long_service_probe(runtime):
    class SlowProbe:
        async def observe(self, role):
            await asyncio.sleep(10)

    runtime.readiness_service.probe = SlowProbe()
    runtime.readiness_service.deadline = 1
    start = time.monotonic()
    result = runtime.dispatch(command(deadline=0.01))
    assert result.error_code == RuntimeErrorCode.TIMEOUT
    assert time.monotonic() - start < 0.5
    assert runtime.dispatch({"command": "start"}).ok


def test_bad_observation_is_bounded_and_never_proves_loaded(runtime):
    class BadProbe:
        async def observe(self, role):
            return {"state": "loaded", "secret": "synthetic diagnostic"}

    runtime.readiness_service.probe = BadProbe()
    response = runtime.dispatch(command())
    assert response.ok
    assert all(row["state"] == "error" for row in response.payload["rows"])
    assert "synthetic diagnostic" not in json.dumps(response.to_message())
    assert runtime.dispatch({"command": "start"}).ok


def test_manifest_delta_and_candidate_import():
    import scarecrow.native_runtime.components as components

    root = Path(__file__).resolve().parents[1]
    assert Path(components.__file__).resolve().is_relative_to(root)
    manifest = suite_test_files()
    assert manifest.count("tests/test_native_runtime_components.py") == 1
    assert manifest.count("tests/test_component_readiness.py") == 1
    assert len(manifest) == len(set(manifest))
    assert (
        hashlib.sha256(
            (root / "scarecrow/components/readiness.py").read_bytes()
        ).hexdigest()
        == "36ac266ba6a951f7ea83b8f7d6b99cae01bf2ee48515cda7d639d672f060e738"
    )


def test_swift_decoder_executes_on_same_python_service_rows(runtime, tmp_path):
    """Compile the production decoder with seeded types, using synthetic frames."""
    if sys.platform != "darwin" or shutil.which("swiftc") is None:
        pytest.skip("native Swift compiler unavailable")
    root = Path(__file__).resolve().parents[1]
    wire = (
        root / "native/ScarecrowMac/Models/ScarecrowBridgeWireTypes.swift"
    ).read_text()
    decoder = wire[wire.index("enum ScarecrowComponentWire {") :]
    source = tmp_path / "main.swift"
    source.write_text(
        "import Foundation\nimport CoreFoundation\n"
        + (
            root / "native/ScarecrowMac/Models/ScarecrowComponentTypes.swift"
        ).read_text()
        + "\nenum ScarecrowBridgeClientError: Error { case invalidFrame }\n"
        + "enum ScarecrowBridgeFrameParser { static let version = 1 }\n"
        + decoder
        + r"""
let input = URL(fileURLWithPath: CommandLine.arguments[1])
let data = try Data(contentsOf: input)
let now = Date(timeIntervalSince1970: 100)
let rows = try ScarecrowComponentWire.rows(
    from: data, requestID: "components-1", generation: 1, now: now)
precondition(rows.count == 4)
precondition(rows[0].configured?.modelID == "configured-A")
precondition(rows[0].observation?.asset?.identity.modelID == "asset-B")
precondition(rows[0].loadedIdentity?.modelID == "runtime-C")
let expired = try ScarecrowComponentWire.rows(
    from: data, requestID: "components-1", generation: 1,
    now: now.addingTimeInterval(31))
precondition(expired.allSatisfy { $0.state == .stale && $0.loadedIdentity == nil })
func reject(_ value: Data, requestID: String = "components-1", generation: Int = 1) {
    do {
        _ = try ScarecrowComponentWire.rows(
            from: value, requestID: requestID, generation: generation, now: now)
        fatalError("malformed or stale frame accepted")
    } catch {}
}
reject(data, requestID: "superseded-request")
reject(data, generation: 2)
var frame = try JSONSerialization.jsonObject(with: data) as! [String: Any]
var payload = frame["payload"] as! [String: Any]
var values = payload["rows"] as! [[String: Any]]
values[1] = values[0]
payload["rows"] = values
frame["payload"] = payload
reject(try JSONSerialization.data(withJSONObject: frame))
reject(Data(repeating: 120, count: 65537))
payload["generation"] = true
frame["payload"] = payload
reject(try JSONSerialization.data(withJSONObject: frame))
print("Swift component evidence decoder verified")
"""
    )
    frame = tmp_path / "frame.json"
    frame.write_text(json.dumps(runtime.dispatch(command()).to_message()))
    executable = tmp_path / "component-smoke"
    built = subprocess.run(
        [
            "/usr/bin/swiftc",
            "-module-cache-path",
            str(tmp_path / "module-cache"),
            str(source),
            "-o",
            str(executable),
        ],
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert built.returncode == 0, built.stderr
    executed = subprocess.run(
        [str(executable), str(frame)],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert executed.returncode == 0, executed.stderr
    assert "Swift component evidence decoder verified" in executed.stdout


def test_existing_bridge_handler_transports_same_component_service(runtime, tmp_path):
    """Exercise production routing/framing; inject only the outbound IO sink."""
    from queue import Queue

    from scarecrow.native_bridge import (
        BRIDGE_PROTOCOL,
        NativeBridgeServer,
        decode_frame,
        encode_frame,
    )

    frames = Queue()

    class Writer:
        def send(self, message, **kwargs):
            frames.put(decode_frame(encode_frame(message)))
            return True

        def close(self):
            return None

        def runs_on_current_thread(self):
            return False

    server = NativeBridgeServer(tmp_path / "unused.sock", runtime=runtime)
    server._writer = Writer()

    def receive(request_id):
        for _ in range(20):
            frame = frames.get(timeout=1)
            if frame.get("request_id") == request_id:
                return frame
        raise AssertionError("missing bridge response")

    try:
        message = command()
        message.update(protocol=BRIDGE_PROTOCOL, version=1, type="command")
        assert server._handle_frame(decode_frame(encode_frame(message)))
        result = receive("components-1")
        assert result["ok"] is True
        row = result["payload"]["rows"][0]
        assert row["configured"]["model_id"] == "configured-A"
        assert row["observation"]["runtime"]["identity"]["model_id"] == "runtime-C"
        server._handle_frame(
            {
                "type": "command",
                "command": "start",
                "request_id": "capture-1",
            }
        )
        assert receive("capture-1")["ok"]
    finally:
        server.close()


def test_inspect_is_readonly_and_off_eventloop(runtime, tmp_path, monkeypatch):
    """Only named asset bytes are read; settings/cache/capture remain untouched."""
    from scarecrow.components.assets import inspect_asset
    from tests.test_component_assets import gguf_bytes

    path = tmp_path / "named.gguf"
    path.write_bytes(gguf_bytes())
    calls = []

    class ReadForbiddenStore:
        def snapshot(self):
            raise AssertionError("inspect must not read or invalidate settings")

        def save(self, *args, **kwargs):
            raise AssertionError("inspect must not persist")

    runtime.component_settings_store = ReadForbiddenStore()
    cached = runtime.component_selection_snapshot()

    def inspect(named, **kw):
        calls.append((named, threading.current_thread().name))
        return inspect_asset(named, **kw)

    monkeypatch.setattr("scarecrow.native_runtime.components.inspect_asset", inspect)
    before = {p: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    result = runtime.dispatch(command("component_inspect", path=str(path)))
    assert result.ok
    assert result.command == "component_inspect"
    assert result.payload["request_id"] == "components-1"
    assert result.payload["generation"] == 1
    assert result.payload["asset"]["path"] == str(path)
    assert (
        result.payload["asset"]["sha256"]
        == hashlib.sha256(path.read_bytes()).hexdigest()
    )
    assert result.payload["load_verified"] is False
    assert "selection" not in result.payload
    assert calls[0][0] == str(path)
    assert calls[0][1] not in {
        "component-observations",
        threading.current_thread().name,
    }
    assert runtime.component_selection_snapshot() is cached
    assert {p: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()} == before
    assert runtime.lifecycle.active is None


@pytest.mark.parametrize(
    "extra",
    [
        {"path": "relative.gguf"},
        {"path": "/named.gguf", "verify": True},
        {"path": "/named.gguf", "expected_revision": 0},
        {"path": "/named.gguf", "expected_sha256": "a" * 64},
        {"path": "/a\x00.gguf"},
        {"path": "/" + "a" * 4096},
    ],
)
def test_inspect_rejects_mutation_fields_and_invalid_paths(runtime, extra):
    assert (
        runtime.dispatch(command("component_inspect", **extra)).error_code
        == RuntimeErrorCode.INVALID_COMMAND
    )
    assert runtime._components_thread is None


@pytest.mark.parametrize("owner_fails", [False, True])
def test_candidate_owner_verification_precedes_atomic_selection_save(
    runtime, tmp_path, owner_fails
):
    from scarecrow.components.assets import LoadReceipt, inspect_asset
    from scarecrow.components.settings_store import SettingsStore
    from tests.test_component_assets import gguf_bytes

    old_path = tmp_path / "working.gguf"
    candidate_path = tmp_path / "candidate.gguf"
    old_path.write_bytes(gguf_bytes())
    candidate_path.write_bytes(gguf_bytes(architecture="llama"))
    store = SettingsStore(project_root=tmp_path, state_root=tmp_path / ".state")
    old_asset = inspect_asset(old_path)
    previous = store.save(
        old_asset,
        expected_revision=0,
        receipt=LoadReceipt(
            "previous-owner", old_asset.sha256, "previous-runtime", True
        ),
    )
    assert previous.load_verified

    class ProcessingOwner:
        owner_id = "synthetic-owner"

        def verify(self, asset, progress):
            assert store.snapshot() == previous
            if owner_fails:
                raise ValueError("synthetic owner rejected candidate")
            return LoadReceipt(self.owner_id, asset.sha256, "synthetic-runtime", True)

    runtime.component_settings_store = store
    runtime.component_processing_owner = ProcessingOwner()
    runtime._component_selection = previous
    candidate = inspect_asset(candidate_path)

    response = runtime.dispatch(
        command(
            "component_select",
            path=str(candidate_path),
            expected_revision=previous.revision,
            expected_sha256=candidate.sha256,
            verify=True,
        )
    )

    if owner_fails:
        assert not response.ok
        assert store.snapshot() == previous
        assert runtime.component_selection_snapshot() == previous
    else:
        assert response.ok
        saved = store.snapshot()
        assert saved.asset == candidate
        assert saved.revision == previous.revision + 1
        assert saved.load_verified
        assert saved.receipt.asset_sha256 == candidate.sha256


def test_select_expected_identity_mismatch_is_stale_and_never_saved(runtime, tmp_path):
    from scarecrow.components.settings_store import SettingsStore
    from tests.test_component_assets import gguf_bytes

    path = tmp_path / "named.gguf"
    path.write_bytes(gguf_bytes())
    store = SettingsStore(project_root=tmp_path, state_root=tmp_path / ".state")
    runtime.component_settings_store = store
    result = runtime.dispatch(
        command(
            "component_select",
            path=str(path),
            expected_revision=0,
            expected_sha256="0" * 64,
        )
    )
    assert result.error_code == RuntimeErrorCode.STALE
    assert store.snapshot().revision == 0
    assert runtime.component_selection_snapshot().asset is None


def test_inspect_bridge_routes_readonly_and_correlates_response(runtime, tmp_path):
    from queue import Queue

    from scarecrow.components.settings_store import SettingsStore
    from scarecrow.native_bridge import NativeBridgeServer, decode_frame, encode_frame
    from tests.test_component_assets import gguf_bytes

    path = tmp_path / "named.gguf"
    path.write_bytes(gguf_bytes())
    runtime.component_settings_store = SettingsStore(
        project_root=tmp_path, state_root=tmp_path / ".state"
    )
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
        frame = command("component_inspect", path=str(path))
        frame.update(protocol="scarecrow.native.bridge", version=1, type="command")
        assert server._handle_frame(decode_frame(encode_frame(frame)))
        for _ in range(20):
            result = frames.get(timeout=1)
            if result.get("request_id") == "components-1":
                break
        else:
            raise AssertionError("missing inspection reply")
        assert result["command"] == "component_inspect"
        assert result["ok"] is True
        assert result["payload"]["request_id"] == "components-1"
        assert result["payload"]["generation"] == 1
        assert result["payload"]["load_verified"] is False
        assert result["payload"]["asset"]["path"] == str(path)
        assert not (tmp_path / ".state").exists()
        assert runtime.component_selection_snapshot().asset is None
    finally:
        server.close()


def test_clear_uses_canonical_offloop_cas_and_fences_duplicates(
    runtime, tmp_path, monkeypatch
):
    from scarecrow.components.assets import inspect_asset
    from scarecrow.components.settings_store import SettingsStore
    from tests.test_component_assets import gguf_bytes

    path = tmp_path / "first.gguf"
    path.write_bytes(gguf_bytes())
    settings = SettingsStore(project_root=tmp_path, state_root=tmp_path / ".state")
    saved = settings.save(inspect_asset(path), expected_revision=0)
    job = settings.admit()
    runtime.component_settings_store = settings
    calls = []
    original = settings.clear

    def clear(**kwargs):
        calls.append(threading.current_thread().name)
        return original(**kwargs)

    monkeypatch.setattr(settings, "clear", clear)
    stale = runtime.dispatch(command("component_clear", expected_revision=0))
    assert stale.error_code == RuntimeErrorCode.STALE
    assert settings.snapshot() == saved
    request = command(
        "component_clear", generation=2, request_id="clear-2", expected_revision=1
    )
    result = runtime.dispatch(request)
    assert result.ok and result.command == "component_clear"
    assert result.payload["generation"] == 2
    assert result.payload["selection"]["revision"] == 2
    assert result.payload["selection"]["asset"] is None
    assert not result.payload["load_verified"]
    assert runtime.component_selection_snapshot().asset is None
    assert runtime.dispatch(request).error_code == RuntimeErrorCode.STALE
    assert len(calls) == 2
    assert all(
        name not in {"component-observations", threading.current_thread().name}
        for name in calls
    )
    assert settings.snapshot().revision == 2
    assert job == saved and job.asset is not None
    assert runtime.lifecycle.active is None


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"expected_revision": True},
        {"expected_revision": -1},
        {"expected_revision": 2**53},
        {"expected_revision": 0, "path": "/unexpected.gguf"},
    ],
)
def test_clear_rejects_invalid_fields_before_worker(runtime, extra):
    result = runtime.dispatch(command("component_clear", **extra))
    assert result.error_code == RuntimeErrorCode.INVALID_COMMAND
    assert runtime._components_thread is None
