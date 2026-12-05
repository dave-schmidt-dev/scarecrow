"""Synthetic same-service admission, bridge and canonical-worker regressions."""

import json
import struct
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from scarecrow.capture_executor import CaptureExecutor
from scarecrow.capture_preferences import CapturePreferencesStore
from scarecrow.components.assets import LoadReceipt, inspect_asset
from scarecrow.components.settings_store import SettingsStore
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import RuntimeErrorCode
from scarecrow.session import Session
from scarecrow.summarizer.backends import (
    GenerationSettings,
    SummaryJob,
    _create_backend,
    _generate,
    bind_summary_job,
)
from tests.helpers import timeout_scale

# Waits only need to be finite; a timeout fence's deadline must still be open
# when the worker reaches its blocking point (30 ms expires before it starts).
_T = 10.0 * timeout_scale()
_TIMEOUT_FENCE = 1.0


def fixture_bytes(name="synthetic"):
    def text(value):
        raw = value.encode()
        return struct.pack("<Q", len(raw)) + raw

    data = b"GGUF" + struct.pack("<IQQ", 3, 1, 2)
    for key, value in {"general.architecture": "gemma4", "general.name": name}.items():
        data += text(key) + struct.pack("<I", 8) + text(value)
    data += text("token_embd.weight") + struct.pack("<IQIQ", 1, 1, 0, 0)
    return data + b"\0" * (-len(data) % 32) + b"\0" * 4


class SyntheticOwner:
    owner_id = "synthetic-canonical-owner"

    def __init__(self):
        self.jobs = []

    def verify(self, asset, progress):
        progress("Synthetic owner receipt")
        return LoadReceipt(self.owner_id, asset.sha256, "fixture", True)

    def create_backend(self, job, ctx_size):
        self.jobs.append((job, ctx_size, threading.current_thread().name))
        return self

    name = "synthetic"
    footer_info = "synthetic only"

    def load(self):
        pass

    def generate(self, system_prompt, user_content):
        return "## Summary\n\nSynthetic evidence.", 10

    def close(self):
        pass


@pytest.fixture
def runtime(tmp_path):
    store = SettingsStore(project_root=tmp_path, state_root=tmp_path / ".state")
    owner = SyntheticOwner()
    runtime = RuntimeCoordinator(
        component_settings_store=store,
        component_processing_owner=owner,
        recordings_root=tmp_path / "recordings",
    )
    yield runtime
    runtime.shutdown()
    if runtime._components_thread:
        runtime._components_thread.join(1)
        assert not runtime._components_thread.is_alive()


def component_request(runtime, name="component_select", generation=1, **payload):
    return runtime.dispatch(
        {
            "command": name,
            "request_id": f"job-{generation}",
            "payload": {"generation": generation, "deadline": 2, **payload},
        }
    )


def select(runtime, tmp_path, generation=1, revision=0, name="first"):
    path = tmp_path / f"{name}.gguf"
    path.write_bytes(fixture_bytes(name))
    result = component_request(
        runtime,
        generation=generation,
        path=str(path),
        expected_revision=revision,
        verify=True,
    )
    assert result.ok, result.to_message()
    assert result.payload["selection"]["receipt"]["synthetic"]
    return runtime.component_selection_snapshot()


def test_revision_guard_fast_admission_and_future_selection(
    runtime, tmp_path, monkeypatch
):
    first = select(runtime, tmp_path)
    assert first.load_verified
    assert runtime.dispatch({"command": "start"}).ok
    assert runtime._capture_component_selection is first
    second = select(runtime, tmp_path, generation=2, revision=1, name="second")
    assert second.revision == 2 and second.asset != first.asset
    assert runtime._capture_component_selection is first
    stale = component_request(
        runtime, generation=3, path=first.asset.path, expected_revision=0
    )
    assert stale.error_code == RuntimeErrorCode.STALE
    assert runtime.component_selection_snapshot() is second
    monkeypatch.setattr(
        runtime.component_settings_store,
        "snapshot",
        lambda: pytest.fail("Blocking store on admission"),
    )
    assert runtime.dispatch({"command": "pause"}).ok
    assert runtime.component_selection_snapshot() is second


@pytest.mark.parametrize(
    "payload",
    [
        {"path": "relative", "expected_revision": 0},
        {"path": "/synthetic", "expected_revision": True},
        {"path": "/synthetic", "expected_revision": 0, "verify": "yes"},
        {"path": "/synthetic", "expected_revision": 0, "extra": True},
    ],
)
def test_invalid_selection_never_blocks_capture(runtime, payload):
    result = component_request(runtime, **payload)
    assert result.error_code == RuntimeErrorCode.INVALID_COMMAND
    assert runtime.dispatch({"command": "start"}).ok
    assert runtime.dispatch({"command": "pause"}).ok


def test_hash_io_off_loop_and_bounded_pending(runtime, tmp_path, monkeypatch):
    started, release = threading.Event(), threading.Event()
    original = runtime.component_settings_store.snapshot
    threads = []

    def slow(**kwargs):
        threads.append(threading.current_thread().name)
        started.set()
        assert release.wait(15)
        return original(**kwargs)

    monkeypatch.setattr(runtime.component_settings_store, "snapshot", slow)
    handle = runtime.dispatch_operation(
        {
            "command": "component_settings",
            "request_id": "slow",
            "payload": {"generation": 1, "deadline": _TIMEOUT_FENCE},
        }
    )
    assert started.wait(_T)
    try:
        assert handle.wait(_T).result.error_code == RuntimeErrorCode.TIMEOUT
        assert (
            component_request(runtime, "component_settings", 2).error_code
            == RuntimeErrorCode.BUSY
        )
        assert runtime.dispatch({"command": "start"}).ok
        assert runtime.dispatch({"command": "pause"}).ok
        assert threads[0] != "component-observations"
    finally:
        release.set()
    limit = time.monotonic() + 10
    while runtime._component_settings_busy and time.monotonic() < limit:
        time.sleep(0.002)
    assert not runtime._component_settings_busy
    assert component_request(runtime, "component_settings", 2).ok


def test_pinned_factory_and_retry_use_frozen_generation(runtime, tmp_path, monkeypatch):
    from scarecrow import config

    selection = select(runtime, tmp_path)
    generation = GenerationSettings(17)
    job = SummaryJob(selection, generation)
    assert SummaryJob.from_payload(job.to_payload()) == job
    monkeypatch.setattr(config, "SUMMARIZER_OUTPUT_BUDGET", 999)
    calls = []

    class Llm:
        def create_chat_completion(self, **kwargs):
            calls.append(kwargs)
            return {
                "choices": [
                    {"message": {"content": "reasoning" if len(calls) == 1 else "done"}}
                ]
            }

    _generate(
        Path(selection.asset.path),
        "synthetic",
        "fixture",
        1024,
        llm=Llm(),
        generation=generation,
    )
    assert [call["max_tokens"] for call in calls] == [17, 17]
    assert [call["temperature"] for call in calls] == [0.3, 0.1]
    with bind_summary_job(job, owner=runtime.component_processing_owner):
        assert _create_backend(ctx_size=1024) is runtime.component_processing_owner
        with pytest.raises(ValueError, match="override"):
            _create_backend("mlx", ctx_size=1024)
    Path(selection.asset.path).write_bytes(fixture_bytes("changed"))
    with pytest.raises(ValueError, match="changed"):
        _create_backend(ctx_size=1024, job=job)


def test_bridge_transports_same_selection_service(runtime, tmp_path):
    from queue import Queue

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

    path = tmp_path / "bridge.gguf"
    path.write_bytes(fixture_bytes())
    server = NativeBridgeServer(tmp_path / "unused.sock", runtime=runtime)
    server._writer = Writer()
    try:
        server._handle_frame(
            {
                "type": "command",
                "command": "component_select",
                "request_id": "bridge-select",
                "payload": {
                    "generation": 1,
                    "deadline": 2,
                    "path": str(path),
                    "expected_revision": 0,
                    "verify": True,
                },
            }
        )
        for _ in range(30):
            frame = frames.get(timeout=2)
            if frame.get("request_id") == "bridge-select":
                break
        assert frame["ok"]
        assert (
            frame["payload"]["selection"]["asset"]["sha256"]
            == inspect_asset(path).sha256
        )
        assert frame["payload"]["selection"]["receipt"]["synthetic"]
        assert runtime.dispatch({"command": "start"}).ok
    finally:
        server.close()


def test_existing_capture_worker_freezes_before_launch_and_persists_admission(
    runtime, tmp_path, monkeypatch, request
):
    import scarecrow.pipeline as pipeline
    from scarecrow.capture_executor.postprocessing import PostprocessingMixin
    from scarecrow.pipeline import PostSessionResult

    selection = select(runtime, tmp_path)
    session = Session(base_dir=tmp_path, name="session")
    session_dir = session.session_dir
    (session_dir / "transcript.jsonl").write_text(
        json.dumps(
            {
                "type": "transcript",
                "text": "Synthetic transcript",
                "elapsed": 0,
                "timestamp": "2026-01-01T00:00:00",
                "source": "mic",
            }
        )
        + "\n"
    )
    session.finalize()
    entered, release, complete = threading.Event(), threading.Event(), threading.Event()
    cfg = SimpleNamespace(
        OBSIDIAN_VAULT_DIR=None,
        SUMMARIZER_OUTPUT_BUDGET=23,
        SUMMARIZER_CHARS_PER_TOKEN=7,
    )

    class Capture(PostprocessingMixin, CaptureExecutor):
        def __init__(self):
            CaptureExecutor.__init__(
                self,
                preferences_store=CapturePreferencesStore(
                    tmp_path / "worker-prefs.json"
                ),
            )
            self._lock = threading.RLock()
            self._session = session
            self._post_processing_pending = self._postprocessing_resumable = True
            self._pipeline_thread = None
            self._pipeline_retry_requested = False
            self._segment = 2
            self._sys_audio = False
            self._skip_summary = False

        def bind_runtime(self, coordinator):
            self._runtime = coordinator

        @property
        def post_processing_pending(self):
            return self._post_processing_pending

        def _default_cfg(self):
            return cfg

    capture = Capture()
    parent_runtime = runtime
    runtime = RuntimeCoordinator(
        capture=capture,
        component_settings_store=parent_runtime.component_settings_store,
        component_processing_owner=parent_runtime.component_processing_owner,
        recordings_root=tmp_path,
    )

    def cleanup():
        runtime.shutdown()
        if runtime._components_thread:
            runtime._components_thread.join(1)
            assert not runtime._components_thread.is_alive()

    request.addfinalizer(cleanup)
    assert capture._runtime is runtime
    assert runtime.dispatch(
        {
            "command": "component_settings",
            "request_id": "restore-selection",
            "payload": {"generation": 1, "deadline": 2},
        }
    ).ok
    assert runtime.component_selection_snapshot() == selection
    runtime._capture_component_selection = selection
    runtime._capture_component_session_id = str(session_dir.resolve())
    owner = runtime.component_processing_owner

    def ordered(session_dir, **kwargs):
        entered.set()
        assert release.wait(2)
        return PostSessionResult(summary_path=kwargs["summarize_fn"]())

    from tests.test_summary_requests import fake_pdf

    capture._summary_pdf_adapter = fake_pdf
    monkeypatch.setattr(pipeline, "run_post_session_pipeline", ordered)
    monkeypatch.setattr(
        "scarecrow.summarizer.prompts._load_permanent_context",
        lambda: "synthetic context",
    )
    outcomes = []

    def finished(*args, **kwargs):
        outcomes.append((args, kwargs))
        complete.set()

    assert capture.begin_postprocessing(finished)
    assert entered.wait(1)
    select(runtime, tmp_path, generation=2, revision=1, name="future")
    cfg.SUMMARIZER_OUTPUT_BUDGET = 999
    cfg.SUMMARIZER_CHARS_PER_TOKEN = 1
    import scarecrow.summarizer.events as events

    class UnreadableConfig:
        def __getattr__(self, name):
            raise AssertionError(f"Worker reread global config: {name}")

    monkeypatch.setattr(events, "config", UnreadableConfig())
    release.set()
    assert complete.wait(2)
    assert outcomes[0][0][0], outcomes
    assert owner.jobs, (
        (session_dir / "summary.md").read_text()
        if (session_dir / "summary.md").exists()
        else [
            event.payload
            for event in runtime.drain_events()
            if "message" in event.payload
        ][-2:]
    )
    assert owner.jobs[0][0].selection == selection
    assert owner.jobs[0][0].generation.output_budget == 23
    assert owner.jobs[0][0].generation.chars_per_token == 7
    assert owner.jobs[0][1] >= 1024
    assert owner.jobs[0][2] == "scarecrow-native-post-session"
    checkpoint = json.loads((session_dir / ".native-pipeline.json").read_text())
    assert checkpoint["version"] == 2 and checkpoint["admission"]["admission_digest"]
    assert checkpoint["summary_version"]["manifest_digest"]
    saved_shards = checkpoint["summary_job"]["selection"]["asset"]["shards"]
    assert saved_shards == list(selection.asset.shards)
    # Recovery loads the immutable job before any later selection/config cache.
    from scarecrow.native_runtime.summary_admission import capture_summary_job

    del capture._component_job_binding
    cfg.SUMMARIZER_OUTPUT_BUDGET = -1  # Invalid future config must not block recovery.
    restored = capture_summary_job(
        runtime,
        cfg,
        Session.open_existing(session_dir),
        selection=None,
    )
    assert restored.selection == selection
    assert restored.generation.output_budget == 23
    assert restored.generation.chars_per_token == 7


def test_bound_heuristics_restore_and_legacy_defaults(runtime, tmp_path, monkeypatch):
    import scarecrow.summarizer.events as events

    selection = select(runtime, tmp_path)
    job = SummaryJob(selection, GenerationSettings(200, chars_per_token=8))
    restored = SummaryJob.from_payload(job.to_payload())
    monkeypatch.setattr(
        events,
        "config",
        SimpleNamespace(
            SUMMARIZER_CHARS_PER_TOKEN=2,
            SUMMARIZER_OUTPUT_BUDGET=5000,
        ),
    )
    sample = "x" * 8000
    assert events._estimate_tokens(sample) == 4000
    assert events._compute_ctx_size(1000) == 7168
    with bind_summary_job(restored):
        assert events._estimate_tokens(sample) == 1000
        assert events._compute_ctx_size(1000) == 2048
        # Explicit legacy binding must clear, then restore, an enclosing job.
        with bind_summary_job(None):
            assert events._estimate_tokens(sample) == 4000
        assert events._estimate_tokens(sample) == 1000
    assert events._estimate_tokens(sample) == 4000
    with pytest.raises(RuntimeError), bind_summary_job(restored):
        raise RuntimeError("synthetic worker failure")
    assert events._compute_ctx_size(1000) == 7168


@pytest.mark.parametrize("value", [True, 0, -1, 1025, 1.5])
def test_invalid_admitted_char_heuristics_are_rejected(value):
    with pytest.raises(ValueError, match="chars-per-token"):
        GenerationSettings(200, chars_per_token=value)


def test_invalidated_selection_preserves_failed_worker_identity(
    runtime, tmp_path, monkeypatch, request
):
    import scarecrow.summarizer.backends as backends
    from scarecrow.capture_executor.postprocessing import PostprocessingMixin

    selected = select(runtime, tmp_path)
    Path(selected.asset.path).write_bytes(fixture_bytes("replaced"))
    assert component_request(runtime, "component_settings", 2).ok
    invalidated = runtime.component_selection_snapshot()
    assert invalidated.invalidated and invalidated.asset == selected.asset
    recordings_root = tmp_path / "isolated-invalidated-recordings"
    session = Session(base_dir=recordings_root, name="failed-admission")
    session.finalize()
    session_dir = session.session_dir
    session.release_active_marker = lambda: pytest.fail("Marker released")
    cfg = SimpleNamespace(
        OBSIDIAN_VAULT_DIR=None,
        SUMMARIZER_OUTPUT_BUDGET=23,
        SUMMARIZER_CHARS_PER_TOKEN=7,
    )
    completed = threading.Event()
    outcomes = []

    class Capture(PostprocessingMixin, CaptureExecutor):
        def __init__(self):
            CaptureExecutor.__init__(
                self,
                preferences_store=CapturePreferencesStore(
                    tmp_path / "worker-prefs.json"
                ),
            )
            self._lock = threading.RLock()
            self._session = session
            self._post_processing_pending = self._postprocessing_resumable = True
            self._pipeline_thread = None
            self._pipeline_retry_requested = False
            self._segment = 2
            self._sys_audio = False
            self._skip_summary = False

        def bind_runtime(self, coordinator):
            self._runtime = coordinator

        @property
        def post_processing_pending(self):
            return self._post_processing_pending

        def _default_cfg(self):
            return cfg

    capture = Capture()
    coordinator = RuntimeCoordinator(
        capture=capture,
        component_settings_store=runtime.component_settings_store,
        component_processing_owner=runtime.component_processing_owner,
        recordings_root=recordings_root,
    )

    def cleanup():
        coordinator.shutdown()
        if coordinator._components_thread:
            coordinator._components_thread.join(1)
            assert not coordinator._components_thread.is_alive()

    request.addfinalizer(cleanup)
    assert component_request(coordinator, "component_settings", 1).ok
    coordinator._capture_component_selection = invalidated
    coordinator._capture_component_session_id = str(session_dir.resolve())
    monkeypatch.setattr(
        backends.gguf_discovery,
        "_discover_gguf",
        lambda **kw: pytest.fail("Legacy backend discovery"),
    )
    monkeypatch.setattr(
        backends, "_load_model", lambda *a: pytest.fail("Legacy model loading")
    )

    def finished(*args, **kwargs):
        outcomes.append((args, kwargs))
        completed.set()

    assert capture.begin_postprocessing(finished)
    assert completed.wait(2)
    assert not outcomes[0][0][0]
    assert "Captured summarizer selection was invalidated" in outcomes[0][0][1]
    assert capture.post_processing_pending
    admitted = capture._component_job_binding[1]
    assert admitted is not None and admitted.selection == invalidated
    assert not runtime.component_processing_owner.jobs
    assert not (session_dir / ".native-pipeline.json").exists()
    assert json.loads((session_dir / ".active").read_text())["summary_job"]
    # A later valid selection cannot replace the failed recording's pin.
    select(
        coordinator,
        tmp_path,
        generation=2,
        revision=invalidated.revision,
        name="later-valid",
    )
    cfg.SUMMARIZER_OUTPUT_BUDGET = 1000
    cfg.SUMMARIZER_CHARS_PER_TOKEN = 1
    completed.clear()
    assert capture.begin_postprocessing(finished)
    assert completed.wait(2)
    assert not outcomes[-1][0][0]
    assert capture._component_job_binding[1] is admitted
    assert capture.post_processing_pending
    assert not runtime.component_processing_owner.jobs
    assert not (session_dir / ".native-pipeline.json").exists()


@pytest.mark.parametrize("fence", ["timeout", "shutdown", "generation"])
@pytest.mark.parametrize("action", ["select", "clear", "invalidate"])
def test_component_publication_fenced_after_slow_store_work(
    runtime, tmp_path, monkeypatch, fence, action
):
    """Events keep the worker blocked until authority is definitely revoked."""
    import scarecrow.components.settings_store as store_module

    store = runtime.component_settings_store
    if action != "select":
        initial = select(runtime, tmp_path)
    else:
        initial = runtime.component_selection_snapshot()
    before = store.path.read_bytes() if store.path.exists() else None
    entered, release, finished = (threading.Event() for _ in range(3))
    original_work = runtime._component_settings_work

    def work(*args, **kwargs):
        try:
            return original_work(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(runtime, "_component_settings_work", work)
    if action == "select":
        original_inspect = store_module.inspect_asset

        def inspect(*args, **kwargs):
            entered.set()
            assert release.wait(_T)
            return original_inspect(*args, **kwargs)

        monkeypatch.setattr(store_module, "inspect_asset", inspect)
        path = tmp_path / "publication.gguf"
        path.write_bytes(fixture_bytes("publication"))
        name, payload = "component_select", {"path": str(path), "expected_revision": 0}
    elif action == "clear":
        original_lock = store._locked

        @contextmanager
        def locked():
            entered.set()
            with original_lock():
                yield

        monkeypatch.setattr(store, "_locked", locked)
        # This is the real flock, not a replacement delay around clear().
        lock = original_lock()
        lock.__enter__()
        name, payload = "component_clear", {"expected_revision": initial.revision}
    else:
        Path(initial.asset.path).write_bytes(fixture_bytes("replaced"))
        original_write = store._write

        def write(*args, **kwargs):
            entered.set()
            assert release.wait(_T)
            return original_write(*args, **kwargs)

        monkeypatch.setattr(store, "_write", write)
        name, payload = "component_settings", {}
    generation = 1 if action == "select" else 2
    handle = runtime.dispatch_operation(
        {
            "command": name,
            "request_id": "publication-fence",
            "payload": {
                "generation": generation,
                "deadline": 0.5 if fence == "timeout" else 2,
                **payload,
            },
        }
    )
    try:
        assert entered.wait(_T)
        assert runtime.dispatch({"command": "start"}).ok
        assert runtime.dispatch({"command": "pause"}).ok
        if fence == "timeout":
            assert handle.wait(_T).result.error_code == RuntimeErrorCode.TIMEOUT
        elif fence == "shutdown":
            runtime.shutdown_components()
            assert handle.wait(_T).result.error_code == RuntimeErrorCode.SHUTTING_DOWN
        else:
            assert component_request(runtime, "component_status", generation + 1).ok
        assert runtime.component_selection_snapshot() is initial
    finally:
        release.set()
        if action == "clear":
            lock.__exit__(None, None, None)
    assert finished.wait(_T)
    if fence == "generation":
        assert handle.wait(_T).result.error_code == RuntimeErrorCode.STALE
    assert (store.path.read_bytes() if store.path.exists() else None) == before
    assert runtime.component_selection_snapshot() is initial


def test_live_snapshot_invalidation_still_publishes(runtime, tmp_path):
    selected = select(runtime, tmp_path)
    Path(selected.asset.path).write_bytes(fixture_bytes("live-replaced"))
    assert component_request(runtime, "component_settings", 2).ok
    invalidated = runtime.component_selection_snapshot()
    assert invalidated.invalidated and invalidated.revision == selected.revision + 1
    assert runtime.component_settings_store.snapshot() == invalidated


@pytest.mark.parametrize("fence", ["timeout", "shutdown", "generation"])
def test_linearized_component_save_reports_success_during_late_fence(
    runtime, tmp_path, monkeypatch, fence
):
    """The post-replace directory fsync cannot turn publication into failure."""
    import scarecrow.components.settings_store as store_module

    store = runtime.component_settings_store
    path = tmp_path / "linearized.gguf"
    path.write_bytes(fixture_bytes("linearized"))
    published, release, finished = (threading.Event() for _ in range(3))
    original_fsync = store_module.os.fsync
    original_work = runtime._component_settings_work

    def fsync(descriptor):
        if store.path.exists():
            published.set()
            assert release.wait(_T)
        return original_fsync(descriptor)

    def work(*args, **kwargs):
        try:
            return original_work(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(store_module.os, "fsync", fsync)
    monkeypatch.setattr(runtime, "_component_settings_work", work)
    handle = runtime.dispatch_operation(
        {
            "command": "component_select",
            "request_id": "linearized",
            "payload": {
                "generation": 1,
                "deadline": _TIMEOUT_FENCE if fence == "timeout" else 2,
                "path": str(path),
                "expected_revision": 0,
            },
        }
    )
    try:
        assert published.wait(_T)
        selected = runtime.component_selection_snapshot()
        assert selected.revision == 1
        if fence == "shutdown":
            runtime.shutdown_components()
        elif fence == "generation":
            assert component_request(runtime, "component_status", 2).ok
        if fence != "generation":
            result = handle.wait(_T).result
            assert result.ok, result.to_message()
            assert result.payload["selection"] == asdict(selected)
    finally:
        release.set()
    assert finished.wait(_T)
    assert handle.wait(_T).result.ok
    assert store.snapshot() == selected


def test_component_staging_does_not_hold_coordinator_fence(
    runtime, tmp_path, monkeypatch
):
    import scarecrow.components.settings_store as store_module

    store = runtime.component_settings_store
    path = tmp_path / "staging.gguf"
    path.write_bytes(fixture_bytes("staging"))
    staged, release, finished = (threading.Event() for _ in range(3))
    original_fsync = store_module.os.fsync
    original_work = runtime._component_settings_work

    def fsync(descriptor):
        staged.set()
        assert release.wait(2)
        return original_fsync(descriptor)

    def work(*args, **kwargs):
        try:
            return original_work(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(store_module.os, "fsync", fsync)
    monkeypatch.setattr(runtime, "_component_settings_work", work)
    handle = runtime.dispatch_operation(
        {
            "command": "component_select",
            "request_id": "staged",
            "payload": {
                "generation": 1,
                "deadline": 2,
                "path": str(path),
                "expected_revision": 0,
            },
        }
    )
    initial = runtime.component_selection_snapshot()
    try:
        assert staged.wait(1)
        assert runtime.dispatch({"command": "start"}).ok
        assert runtime.dispatch({"command": "pause"}).ok
        runtime.shutdown_components()
        assert handle.wait(1).result.error_code == RuntimeErrorCode.SHUTTING_DOWN
    finally:
        release.set()
    assert finished.wait(1)
    assert not store.path.exists()
    assert not list(store.root.glob(".*.tmp"))
    assert runtime.component_selection_snapshot() is initial
