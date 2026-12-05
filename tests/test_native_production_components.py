"""Production bridge composition stays passive until explicit GGUF verification."""

import asyncio
import struct
from pathlib import Path
from types import SimpleNamespace

import pytest

from scarecrow.archive_model_worker import SUMMARY_CALL_TIMEOUT, ChildGgufBackend
from scarecrow.components.assets import LoadReceipt, inspect_asset
from scarecrow.components.settings_store import Selection
from scarecrow.components.types import ComponentRole, ReadinessState
from scarecrow.native_bridge import server as bridge_server
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.native_runtime.component_configuration import (
    production_component_configuration,
)
from scarecrow.native_runtime.production_components import (
    InstalledDependencyProbe,
    NativeSummarizerProcessingOwner,
)
from scarecrow.summarizer.backends import (
    GenerationSettings,
    SummaryJob,
    _create_backend,
    bind_summary_job,
)


def _gguf_bytes(name: str, architecture: str = "gemma4") -> bytes:
    def text(value: str) -> bytes:
        raw = value.encode()
        return struct.pack("<Q", len(raw)) + raw

    data = b"GGUF" + struct.pack("<IQQ", 3, 1, 2)
    for key, value in {
        "general.architecture": architecture,
        "general.name": name,
    }.items():
        data += text(key) + struct.pack("<I", 8) + text(value)
    data += text("token_embd.weight") + struct.pack("<IQIQ", 1, 1, 0, 0)
    return data + b"\0" * (-len(data) % 32) + b"\0" * 4


def _asset(tmp_path: Path, name: str = "selected", architecture: str = "gemma4"):
    path = tmp_path / f"{name}.gguf"
    path.write_bytes(_gguf_bytes(name, architecture))
    return inspect_asset(path)


def test_default_server_composes_production_components_from_launcher_roots(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    state = project / ".state" / "components"
    monkeypatch.setenv("SCARECROW_COMPONENT_PROJECT_ROOT", str(project))
    monkeypatch.setenv("SCARECROW_COMPONENT_STATE_ROOT", str(state))
    capture_requests = []
    monkeypatch.setattr(
        bridge_server,
        "ScarecrowHeadlessCaptureOwner",
        lambda **kwargs: capture_requests.append(kwargs),
    )
    monkeypatch.setattr(
        bridge_server.RuntimeCoordinator, "recover_postprocessing", lambda self: None
    )

    server = bridge_server.NativeBridgeServer(tmp_path / "native.sock")
    try:
        runtime = server.runtime
        assert isinstance(runtime.readiness_service.probe, InstalledDependencyProbe)
        assert isinstance(
            runtime.component_processing_owner, NativeSummarizerProcessingOwner
        )
        assert runtime.component_settings_store.project == project
        assert runtime.component_settings_store.root == state
        assert capture_requests == [
            {
                "health_path": Path(__file__).resolve().parents[1]
                / ".logs"
                / "capture_health.json"
            }
        ]
    finally:
        server.runtime.shutdown()


def test_custom_runtime_and_factory_paths_keep_their_injected_runtime(monkeypatch):
    monkeypatch.setattr(
        bridge_server,
        "production_component_configuration",
        lambda: pytest.fail("production composition must not replace injection"),
    )
    runtime = SimpleNamespace(bind_event_sink=lambda sink: None)
    assert bridge_server.NativeBridgeServer(runtime=runtime).runtime is runtime

    created = SimpleNamespace()

    def factory(sink):
        return created

    assert bridge_server.NativeBridgeServer(runtime_factory=factory).runtime is created


def test_passive_refresh_uses_metadata_and_never_constructs_backend(
    monkeypatch,
):
    lookups = []

    def version(package):
        lookups.append(package)
        return "9.9"

    def forbidden_backend(*args, **kwargs):
        pytest.fail("passive readiness must not construct a model backend")

    monkeypatch.setattr("scarecrow.summarizer.backends._GgufBackend", forbidden_backend)
    monkeypatch.setattr(
        "scarecrow.native_runtime.production_components.metadata.version", version
    )
    monkeypatch.setattr(
        "scarecrow.summarizer.llama_server_backend.resolve_server_binary",
        lambda: Path("/synthetic/llama-server"),
    )
    monkeypatch.setattr(
        "scarecrow.summarizer.llama_server_backend._server_version",
        lambda _binary: (1, 1, 1),
    )
    service, _, _ = production_component_configuration(
        project_root=Path("/project"), state_root=Path("/project/.state/components")
    )

    rows = asyncio.run(service.refresh())
    assert {row.state for row in rows} == {ReadinessState.UNKNOWN}
    assert all(row.loaded_identity is None for row in rows)
    assert all("runtime identity unavailable" in row.observation.source for row in rows)
    assert set(lookups) == {"speech-stack", "pyannote-audio"}


def test_missing_dependency_is_actionable_and_installed_runtime_stays_unknown(
    monkeypatch,
):
    monkeypatch.setattr(
        "scarecrow.native_runtime.production_components.metadata.version",
        lambda _package: "1.2.3",
    )
    monkeypatch.setattr(
        "scarecrow.summarizer.llama_server_backend.resolve_server_binary",
        lambda: (_ for _ in ()).throw(FileNotFoundError("missing")),
    )
    probe = InstalledDependencyProbe()

    async def observe_all():
        return [await probe.observe(role) for role in ComponentRole]

    observed = asyncio.run(observe_all())
    summary = next(row for row in observed if row.role is ComponentRole.SUMMARIZATION)
    assert summary.state is ReadinessState.MISSING_DEPENDENCY
    assert summary.dependency == "llama-server 1.1.1 or newer"
    assert all(
        row.state is ReadinessState.UNKNOWN
        for row in observed
        if row.role is not ComponentRole.SUMMARIZATION
    )


@pytest.mark.parametrize("fail_load", [False, True])
@pytest.mark.parametrize(
    ("architecture", "runtime"),
    [("gemma4", "llama-cpp-python"), ("qwen4", "llama-server")],
)
def test_explicit_verify_uses_only_selected_asset_and_always_closes(
    tmp_path, monkeypatch, fail_load, architecture, runtime
):
    asset = _asset(tmp_path, architecture=architecture)
    made = []

    class FakeBackend:
        def __init__(self, path, ctx_size, generation):
            self.path = path
            self.ctx_size = ctx_size
            self.generation = generation
            self.closed = False
            made.append(self)

        def load(self):
            if fail_load:
                raise RuntimeError("fixture load failure")

        def close(self):
            self.closed = True

    monkeypatch.setattr("scarecrow.summarizer.backends._GgufBackend", FakeBackend)
    owner = NativeSummarizerProcessingOwner()
    progress = []
    if fail_load:
        with pytest.raises(RuntimeError, match="fixture load failure"):
            owner.verify(asset, progress.append)
    else:
        receipt = owner.verify(asset, progress.append)
        assert receipt == LoadReceipt(owner.owner_id, asset.sha256, runtime, False)
    assert len(made) == 1
    assert made[0].path == Path(asset.path)
    assert made[0].ctx_size == 2048
    assert made[0].closed
    assert progress[0] == "Loading explicitly selected summarizer"
    if not fail_load:
        assert "Selected summarizer loaded" in progress


def forbidden_in_parent_backend(*_args):
    raise AssertionError("the summary model must not load in the bridge process")


def test_pinned_job_backend_preserves_admitted_asset_context_and_generation(
    tmp_path, monkeypatch
):
    asset = _asset(tmp_path, "admitted")
    receipt = LoadReceipt(
        "native-bridge-summarizer", asset.sha256, "llama-cpp-python", False
    )
    generation = GenerationSettings(256, temperature=0.2, top_k=12)
    job = SummaryJob(Selection(7, asset, receipt), generation)
    spawned = []
    monkeypatch.setattr(
        "scarecrow.summarizer.backends._GgufBackend", forbidden_in_parent_backend
    )
    owner = NativeSummarizerProcessingOwner()
    with bind_summary_job(job, owner=owner):
        backend = _create_backend(ctx_size=8192)
    # The model loads only in the killable child, from the admitted job.
    assert isinstance(backend, ChildGgufBackend)
    assert backend._timeout == SUMMARY_CALL_TIMEOUT
    backend._child_factory = lambda *args: (
        spawned.append(args)
        or SimpleNamespace(terminate_and_reap=lambda _timeout: True)
    )
    backend.load()
    backend.close()
    assert spawned == [(job, 8192)]
    assert Path(spawned[0][0].selection.asset.path) == Path(asset.path)
    assert spawned[0][0].generation == generation


def test_default_runtime_verify_command_binds_receipt_to_pinned_summary(
    tmp_path, monkeypatch
):
    project = tmp_path / "project"
    monkeypatch.setenv("SCARECROW_COMPONENT_PROJECT_ROOT", str(project))
    monkeypatch.setenv(
        "SCARECROW_COMPONENT_STATE_ROOT", str(project / ".state" / "components")
    )
    monkeypatch.setattr(
        bridge_server, "ScarecrowHeadlessCaptureOwner", lambda **_kwargs: None
    )
    monkeypatch.setattr(RuntimeCoordinator, "recover_postprocessing", lambda self: None)
    asset_path = tmp_path / "admitted.gguf"
    asset_path.write_bytes(_gguf_bytes("admitted"))
    made = []

    class FakeBackend:
        def __init__(self, path, ctx_size, generation):
            self.path = path
            self.ctx_size = ctx_size
            self.generation = generation
            made.append(self)

        def load(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr("scarecrow.summarizer.backends._GgufBackend", FakeBackend)
    server = bridge_server.NativeBridgeServer(tmp_path / "native.sock")
    runtime = server.runtime
    try:
        response = runtime.dispatch(
            {
                "command": "component_select",
                "request_id": "production-select-1",
                "payload": {
                    "generation": 1,
                    "deadline": 3,
                    "path": str(asset_path),
                    "expected_revision": 0,
                    "verify": True,
                },
            }
        )
        assert response.ok, response.to_message()
        selection = runtime.component_selection_snapshot()
        assert selection.asset.path == str(asset_path)
        assert selection.receipt == LoadReceipt(
            runtime.component_processing_owner.owner_id,
            selection.asset.sha256,
            "llama-cpp-python",
            False,
        )
        assert len(made) == 1 and made[0].path == Path(asset_path)
        status = runtime.dispatch(
            {
                "command": "component_status",
                "request_id": "production-status-2",
                "payload": {"generation": 2, "deadline": 3},
            }
        )
        assert status.ok, status.to_message()
        summary_row = next(
            row for row in status.payload["rows"] if row["role"] == "summarization"
        )
        assert summary_row["state"] == ReadinessState.UNKNOWN
        assert summary_row["observation"]["runtime"] is None
        job = SummaryJob(selection, GenerationSettings(256, top_k=10))
        with bind_summary_job(job, owner=runtime.component_processing_owner):
            backend = _create_backend(ctx_size=4096)
        # Generation loads in the killable child, never in the bridge process.
        assert isinstance(backend, ChildGgufBackend)
        assert len(made) == 1
        assert backend._job == job and backend._ctx_size == 4096
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("mutation", ["rewrite", "delete"])
def test_pinned_job_backend_rejects_asset_changed_after_verification(
    tmp_path, monkeypatch, mutation
):
    asset = _asset(tmp_path, "admitted")
    receipt = LoadReceipt(
        "native-bridge-summarizer", asset.sha256, "llama-cpp-python", False
    )
    job = SummaryJob(Selection(7, asset, receipt), GenerationSettings(256))
    path = Path(asset.path)
    if mutation == "rewrite":
        path.write_bytes(_gguf_bytes("replaced"))
    else:
        path.unlink()

    def forbidden_backend(*args, **kwargs):
        pytest.fail("changed asset must not construct a backend")

    monkeypatch.setattr("scarecrow.summarizer.backends._GgufBackend", forbidden_backend)
    owner = NativeSummarizerProcessingOwner()
    owner_calls = []
    monkeypatch.setattr(owner, "create_backend", lambda *args: owner_calls.append(args))
    expected = ValueError if mutation == "rewrite" else (ValueError, OSError)
    with bind_summary_job(job, owner=owner), pytest.raises(expected):
        _create_backend(ctx_size=8192)
    assert owner_calls == []
