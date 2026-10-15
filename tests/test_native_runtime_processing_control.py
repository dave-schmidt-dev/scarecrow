"""Processing-control commands, fenced polling, and stage-exit acknowledgement."""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

from scarecrow.capture_executor import CaptureExecutor
from scarecrow.capture_executor.postprocessing import PostprocessingMixin
from scarecrow.capture_lifecycle import OperationKind
from scarecrow.capture_preferences import CapturePreferencesStore
from scarecrow.components.assets import Asset, LoadReceipt
from scarecrow.components.gguf_metadata import GGUFMetadata
from scarecrow.components.settings_store import Selection
from scarecrow.native_runtime import (
    CommandName,
    DecisionKind,
    DecisionResult,
    EventName,
    QueueDecisionAdapter,
    RuntimeCommand,
    RuntimeCoordinator,
    RuntimeState,
    ScarecrowHeadlessCaptureOwner,
    WriterLease,
)
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.session import Session
from scarecrow.summarizer.backends import GenerationSettings, SummaryJob
from tests._native_runtime_support import (
    _HeadlessBatch,
    _HeadlessResource,
    _HeadlessSession,
    _HeadlessTranscriber,
    _rotating_owner,
    command,
)


@pytest.mark.parametrize(
    ("method", "kind"),
    [
        ("request_speaker_decision", DecisionKind.SPEAKER),
        ("request_summary_decision", DecisionKind.SUMMARY),
        ("request_task_decision", DecisionKind.TASK),
    ],
)
def test_tui_and_native_decision_services_cover_all_typed_kinds(method, kind) -> None:
    """The native queue adapter exposes every typed decision kind."""

    def answer(request):
        return DecisionResult(
            request.request_id,
            request.kind,
            f"{request.kind.value}-answer",
        )

    adapters = (QueueDecisionAdapter(on_request=answer),)
    for adapter in adapters:
        runtime = RuntimeCoordinator(decision_adapter=adapter)
        result = getattr(runtime, method)("choose", options=("yes",))
        assert result is not None
        assert result.kind is kind


def test_command_message_accepts_typed_payload() -> None:
    parsed = RuntimeCommand.from_message(
        {
            "version": 1,
            "type": "command",
            "command": "task",
            "id": 7,
            "text": "Call back",
        }
    )
    assert parsed.name is CommandName.TASK
    assert parsed.request_id == "7"
    assert parsed.payload == {"text": "Call back"}


def test_writer_lease_rejects_competing_owner() -> None:
    lease = WriterLease()
    lease.acquire("tui")
    with pytest.raises(RuntimeError):
        lease.acquire("bridge")
    lease.release("tui")
    lease.acquire("bridge")


def test_concrete_headless_owner_shares_capture_batching_and_marker_teardown(
    tmp_path,
) -> None:
    session = _HeadlessSession(tmp_path)
    mic = _HeadlessResource()
    system = _HeadlessResource()
    aec = _HeadlessResource()
    batch = _HeadlessBatch()
    handle = type("Tap", (), {"sample_rate": 48_000})()

    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        mic_tap_handle=handle,
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: mic,
        sys_capture_factory=lambda **_kwargs: system,
        aec_factory=lambda **_kwargs: aec,
        batch_factory=lambda **_kwargs: batch,
    )
    # Keep the real timer thread/start/join, but only the explicit poll advances
    # this fixture. Event.set still wakes teardown immediately.
    import threading

    class ManualPollEvent:
        def __init__(self):
            self.event = threading.Event()

        def wait(self, timeout=None):
            return self.event.wait()

        def clear(self):
            self.event.clear()

        def set(self):
            self.event.set()

        def is_set(self):
            return self.event.is_set()

    owner._stop_event = ManualPollEvent()
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start", session_name="native")).ok
    owner.poll(2)
    assert mic.started and system.started and aec.started
    assert batch.calls == ["poll"]
    assert any(event.name is EventName.METER for event in runtime.drain_events())
    assert runtime.dispatch(command("pause", "pause")).ok
    assert runtime.dispatch(command("resume", "resume")).ok
    assert runtime.dispatch(command("stop", "stop")).ok
    assert batch.calls[-3:] == ["pause-drain", "flush", "shutdown"]
    assert session.finalized and not session.released
    assert owner.post_processing_pending
    # Marker release is a phase-2 boundary, not part of audio stop or runtime
    # shutdown. The explicit completion hook closes it after post-processing.
    runtime.shutdown()
    assert not session.released
    assert owner.post_processing_pending
    owner.complete_postprocessing()
    assert session.released
    assert not owner.post_processing_pending


def test_paused_poll_keeps_meters_zero_after_pause(tmp_path) -> None:
    session = _HeadlessSession(tmp_path)
    mic = _HeadlessResource()
    system = _HeadlessResource()
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        mic_tap_handle=type("Tap", (), {"sample_rate": 48_000})(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: mic,
        sys_capture_factory=lambda **_kwargs: system,
        aec_factory=lambda **_kwargs: _HeadlessResource(),
    )
    events: list = []
    runtime = RuntimeCoordinator(capture=owner, event_sink=events.append)

    assert runtime.dispatch(command("start")).ok
    assert runtime.dispatch(command("pause", "pause")).ok
    owner.poll(elapsed=2)

    meters = [event for event in events if event.name is EventName.METER]
    assert meters[-1].payload["mic"] == 0.0
    assert meters[-1].payload["system"] == 0.0


def test_lifecycle_fenced_poll_emits_meter_without_vad_or_recovery(
    tmp_path,
) -> None:
    fixture = _rotating_owner(tmp_path)
    assert fixture.runtime.dispatch(command("start")).ok
    fenced: list[str] = []
    fixture.owner.recover_aec_if_dead = (  # type: ignore[method-assign]
        lambda: fenced.append("recovery")
    )

    entered = threading.Event()
    release = threading.Event()
    handle = fixture.runtime.lifecycle.dispatch_operation(
        OperationKind.ROTATION,
        lambda _token: (entered.set(), release.wait(1.0))[1],
        operation_id="meter-fence",
    )
    assert entered.wait(1.0)
    fixture.owner.poll(elapsed=2)

    assert fixture.batch.calls == []
    assert fenced == []
    assert any(event.name is EventName.METER for event in fixture.events)

    release.set()
    assert handle.wait(1.0).ok


def test_processing_skip_preserves_session_and_discard_moves_after_stage_exit(
    tmp_path,
) -> None:
    session = Session(base_dir=tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(sys_audio=True)
    owner._session = session
    owner._segment = 2
    owner._post_processing_pending = True

    skipped = owner.request_processing_control("skip")
    control_path = session.session_dir / ".native-processing-control.json"
    assert skipped == {"action": "skip", "pending": True}
    assert json.loads(control_path.read_text(encoding="utf-8")) == {
        "action": "skip",
        "n_segments": 2,
        "requested_at": json.loads(control_path.read_text(encoding="utf-8"))[
            "requested_at"
        ],
        "skip_summary": False,
        "sys_audio_enabled": True,
        "version": 1,
    }
    assert session.session_dir.exists()

    escalated = owner.request_processing_control("discard")
    assert escalated["action"] == "discard"
    target = owner.finish_processing_control("discard")

    assert target is not None
    discarded = tmp_path / ".discarded" / session.session_dir.name
    assert target == str(discarded)
    assert discarded.exists()
    assert not session.session_dir.exists()
    assert not (discarded / ".active").exists()
    assert not owner.post_processing_pending


def test_processing_control_persists_before_stop_marks_pipeline_pending(
    tmp_path,
) -> None:
    session = Session(base_dir=tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(sys_audio=False)
    owner._session = session
    owner._recording = True
    owner._post_processing_pending = False
    runtime = RuntimeCoordinator(capture=owner)
    runtime._state = RuntimeState.PROCESSING

    response = runtime.dispatch(command("skip_processing", "early-control"))

    assert response.ok
    assert response.payload["action"] == "skip"
    assert owner.processing_control() == "skip"


@pytest.mark.parametrize(
    "payload",
    ["not json", '{"version":2,"action":"skip"}', '{"version":1,"action":"x"}'],
)
def test_processing_control_rejects_malformed_state(tmp_path, payload) -> None:
    session = Session(base_dir=tmp_path)
    owner = ScarecrowHeadlessCaptureOwner()
    owner._session = session
    (session.session_dir / ".native-processing-control.json").write_text(
        payload, encoding="utf-8"
    )

    with pytest.raises(RuntimeError, match="processing control is malformed"):
        owner.processing_control()


def test_discard_move_failure_keeps_protected_session_for_retry(
    tmp_path, monkeypatch
) -> None:
    session = Session(base_dir=tmp_path)
    owner = ScarecrowHeadlessCaptureOwner()
    owner._session = session
    owner._post_processing_pending = True
    owner.request_processing_control("discard")
    original_rename = type(session.session_dir).rename

    def fail_target_rename(path, target):
        if path == session.session_dir:
            raise OSError("synthetic move failure")
        return original_rename(path, target)

    monkeypatch.setattr(type(session.session_dir), "rename", fail_target_rename)

    with pytest.raises(OSError, match="synthetic move failure"):
        owner.finish_processing_control("discard")

    assert session.session_dir.exists()
    assert session.active_marker_path.exists()
    assert owner.processing_control() == "discard"
    assert owner.post_processing_pending


def test_recovered_pipeline_honors_persisted_processing_control(
    tmp_path, monkeypatch
) -> None:
    from scarecrow import config as config_module

    recordings = tmp_path / "recordings"
    session = Session(base_dir=recordings)
    session.finalize()
    marker = json.loads(session.active_marker_path.read_text(encoding="utf-8"))
    marker.update({"pid": 2_000_000_000, "create_time": 1.0})
    session.active_marker_path.write_text(json.dumps(marker), encoding="utf-8")
    (session.session_dir / ".native-processing-control.json").write_text(
        json.dumps(
            {
                "version": 1,
                "action": "skip",
                "n_segments": 3,
                "sys_audio_enabled": True,
                "skip_summary": False,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(config_module.config, "DEFAULT_RECORDINGS_DIR", recordings)
    owner = ScarecrowHeadlessCaptureOwner()

    assert owner.recover_postprocessing() == "resumable"
    assert owner.processing_control() == "skip"
    checkpoint = json.loads(
        (session.session_dir / ".native-pipeline.json").read_text(encoding="utf-8")
    )
    assert checkpoint == {
        "version": 1,
        "completed": [],
        "n_segments": 3,
        "sys_audio_enabled": True,
        "skip_summary": False,
    }


def test_summary_job_resolves_production_default_and_qualifies_frozen_asset(
    tmp_path, monkeypatch
) -> None:
    from scarecrow.native_runtime import summary_admission
    from scarecrow.summarizer import gguf_discovery

    production_path = tmp_path / "configured-26b.gguf"
    live_path = tmp_path / "live-12b.gguf"
    production_asset = Asset(
        str(production_path),
        "a" * 64,
        128,
        GGUFMetadata("gemma4", "production", 2, None, 1),
    )
    explicit_asset = Asset(
        str(tmp_path / "explicit.gguf"),
        "b" * 64,
        128,
        GGUFMetadata("gemma4", "explicit", 2, None, 1),
    )
    discovered = []
    monkeypatch.setattr(
        gguf_discovery,
        "_discover_gguf",
        lambda pattern: discovered.append(pattern) or production_path,
    )
    monkeypatch.setattr(
        summary_admission,
        "inspect_asset",
        lambda path, *, progress: production_asset,
    )
    from scarecrow import config

    monkeypatch.setattr(config, "LIVE_SUMMARY_GGUF", live_path)
    source_cfg = SimpleNamespace(
        SUMMARIZER_OUTPUT_BUDGET=71,
        SUMMARIZER_CHARS_PER_TOKEN=6,
    )
    session = SimpleNamespace(session_dir=tmp_path / "default-session")
    session.session_dir.mkdir()
    runtime = SimpleNamespace(document_store=RecordingDocumentStore(tmp_path))

    default_job = summary_admission.capture_summary_job(
        runtime, source_cfg, session, selection=Selection()
    )
    assert discovered == [None]
    assert default_job.selection.asset == production_asset
    assert default_job.selection.asset.path != str(live_path)
    source_cfg.SUMMARIZER_OUTPUT_BUDGET = 900
    assert default_job.generation.output_budget == 71

    selected = Selection(revision=4, asset=explicit_asset)
    explicit_job = summary_admission.capture_summary_job(
        runtime,
        SimpleNamespace(
            SUMMARIZER_OUTPUT_BUDGET=33,
            SUMMARIZER_CHARS_PER_TOKEN=5,
        ),
        session,
        selection=selected,
    )
    owner = SimpleNamespace(owner_id="fixture-owner")
    verified = []

    def verify(asset, processing_owner, progress):
        verified.append((asset, processing_owner))
        progress("Fixture owner verified the frozen asset")
        return LoadReceipt(processing_owner.owner_id, asset.sha256, "fixture", True)

    monkeypatch.setattr(summary_admission, "verify_with_owner", verify)
    qualified = summary_admission.qualify_summary_job(explicit_job, owner)
    assert verified == [(explicit_asset, owner)]
    assert qualified.selection.asset is explicit_asset
    assert qualified.selection.receipt.asset_sha256 == explicit_asset.sha256
    assert discovered == [None]
    inspected = []
    progress = []
    monkeypatch.setattr(
        summary_admission,
        "inspect_asset",
        lambda path, *, progress: inspected.append(path) or explicit_asset,
    )
    assert (
        summary_admission.qualify_summary_job(
            qualified, owner, progress=progress.append
        )
        is qualified
    )
    assert inspected == [explicit_asset.path]
    assert "Validating captured summarizer asset identity" in progress
    changed_asset = Asset(
        explicit_asset.path,
        "d" * 64,
        explicit_asset.size,
        explicit_asset.metadata,
    )
    monkeypatch.setattr(
        summary_admission,
        "inspect_asset",
        lambda _path, *, progress: changed_asset,
    )
    with pytest.raises(ValueError, match="Captured summarizer asset changed"):
        summary_admission.qualify_summary_job(qualified, owner)

    invalidated = Selection(revision=5, asset=explicit_asset, invalidated=True)
    invalidated_job = summary_admission.capture_summary_job(
        runtime,
        SimpleNamespace(
            SUMMARIZER_OUTPUT_BUDGET=33,
            SUMMARIZER_CHARS_PER_TOKEN=5,
        ),
        session,
        selection=invalidated,
    )
    with pytest.raises(ValueError, match="was invalidated"):
        summary_admission.qualify_summary_job(invalidated_job, owner)
    assert len(verified) == 1


def test_stop_ack_precedes_worker_admission_and_reports_owner_failure(
    tmp_path, monkeypatch
) -> None:
    from scarecrow.native_runtime import summary_admission

    recordings = tmp_path / "recordings"
    session_dir = recordings / "slow-admission"
    frozen_session = Session(base_dir=recordings, name="slow-admission")
    entered, release, completed = (threading.Event() for _ in range(3))
    frozen_selections = []
    default_asset = Asset(
        str(tmp_path / "production.gguf"),
        "a" * 64,
        128,
        GGUFMetadata("gemma4", "production", 2, None, 1),
    )

    class Capture(PostprocessingMixin, CaptureExecutor):
        def __init__(self):
            CaptureExecutor.__init__(
                self,
                start=self._start,
                stop=self._stop,
                preferences_store=CapturePreferencesStore(
                    tmp_path / "capture-prefs.json"
                ),
            )
            self._lock = threading.RLock()
            self._pipeline_thread = None
            self._pipeline_retry_requested = False
            self._segment = 1
            self._sys_audio = False
            self._skip_summary = False
            self._runtime = None
            self._component_job_binding = None
            self._legacy_reprocessing_start = None

        def bind_runtime(self, runtime):
            self._runtime = runtime

        def _start(self, _payload):
            session_dir.mkdir(parents=True, exist_ok=True)
            self._session = frozen_session
            return "started"

        def _stop(self):
            frozen_session.finalize()
            self._post_processing_pending = True
            self._postprocessing_resumable = True
            return "stopped"

        @property
        def post_processing_pending(self):
            return self._post_processing_pending

        def _default_cfg(self):
            return SimpleNamespace(
                OBSIDIAN_VAULT_DIR=None,
                SUMMARIZER_OUTPUT_BUDGET=40,
                SUMMARIZER_CHARS_PER_TOKEN=4,
            )

    capture = Capture()
    owner = SimpleNamespace(owner_id="fixture-owner")
    runtime = RuntimeCoordinator(
        capture=capture,
        component_processing_owner=owner,
        recordings_root=recordings,
    )

    def capture_job(_runtime, _cfg, _session, *, selection, progress):
        frozen_selections.append(selection)
        progress("Fixture production model selected")
        return SummaryJob(
            Selection(revision=selection.revision, asset=default_asset),
            GenerationSettings(40),
        )

    def qualify(_job, _owner, *, progress):
        progress("Fixture owner verification started")
        entered.set()
        assert release.wait(2)
        raise ValueError("fixture owner refused the selected asset")

    monkeypatch.setattr(summary_admission, "capture_summary_job", capture_job)
    monkeypatch.setattr(summary_admission, "qualify_summary_job", qualify)
    monkeypatch.setattr(
        summary_admission,
        "prepare_pipeline_admission",
        lambda *_args, **_kwargs: pytest.fail("failed qualification was admitted"),
    )
    outcome = []

    def event_sink(event):
        if event.name is EventName.PIPELINE_FINISHED:
            outcome.append(event)
            completed.set()

    runtime.bind_event_sink(event_sink)

    try:
        assert runtime.dispatch(command("start", "start-admission")).ok
        frozen_selection = runtime._capture_component_selection
        later_selection = Selection(
            revision=1,
            asset=Asset(
                str(tmp_path / "later.gguf"),
                "c" * 64,
                128,
                GGUFMetadata("gemma4", "later", 2, None, 1),
            ),
        )
        with runtime._components_lock:
            runtime._component_selection = later_selection

        stopped = runtime.dispatch(command("stop", "stop-admission"))
        assert stopped.ok
        assert capture.post_processing_pending
        assert runtime._postprocessing_ready
        assert not entered.is_set()
        assert runtime.start_pending_postprocessing()
        assert entered.wait(1)
        assert frozen_selections == [frozen_selection]
        messages = [
            event.payload.get("message", "") for event in runtime.drain_events()
        ]
        assert "Fixture owner verification started" in messages

        release.set()
        assert completed.wait(1)
        assert not outcome[0].payload["success"]
        assert (
            outcome[0]
            .payload["error"]
            .startswith("Pinned selection unavailable: immutable admission required")
        )
        assert (
            "ValueError: fixture owner refused the selected asset"
            in outcome[0].payload["error"]
        )
        assert capture.post_processing_pending
        assert runtime.state is RuntimeState.PROCESSING
    finally:
        release.set()
        runtime.shutdown()


def test_failed_process_retries_persisted_source_after_runtime_restart(
    tmp_path, monkeypatch
) -> None:
    import scarecrow.pipeline as pipeline
    from scarecrow.native_runtime import summary_admission, summary_versions

    recordings = tmp_path / "recordings"
    session = Session(base_dir=recordings, name="retry-source")
    session_dir = session.session_dir
    transcript = session_dir / "transcript.jsonl"
    notes = session_dir / "notes.md"
    transcript.write_bytes(b"transcript before failed Process\n")
    notes.write_bytes(b"notes before failed Process\n")
    session.finalize()
    asset = Asset(
        str(tmp_path / "pinned-production.gguf"),
        "a" * 64,
        128,
        GGUFMetadata("gemma4", "production", 2, None, 1),
    )
    frozen_selection = Selection(revision=4, asset=asset)
    cfg = SimpleNamespace(
        OBSIDIAN_VAULT_DIR=None,
        SUMMARIZER_OUTPUT_BUDGET=37,
        SUMMARIZER_CHARS_PER_TOKEN=6,
    )
    owner = SimpleNamespace(owner_id="fixture-owner")

    class Capture(PostprocessingMixin, CaptureExecutor):
        def __init__(self):
            CaptureExecutor.__init__(
                self,
                preferences_store=CapturePreferencesStore(
                    tmp_path / "retry-prefs.json"
                ),
            )
            self._lock = threading.RLock()
            self._session = session
            self._post_processing_pending = self._postprocessing_resumable = True
            self._pipeline_thread = None
            self._pipeline_retry_requested = False
            self._component_job_binding = None
            self._legacy_reprocessing_start = None
            self._segment = 1
            self._sys_audio = False
            self._skip_summary = False

        def bind_runtime(self, runtime):
            self._runtime = runtime

        @property
        def post_processing_pending(self):
            return self._post_processing_pending

        def _default_cfg(self):
            return cfg

    capture = Capture()
    runtime = RuntimeCoordinator(
        capture=capture,
        component_processing_owner=owner,
        recordings_root=recordings,
    )
    runtime._capture_component_selection = frozen_selection
    runtime._capture_component_session_id = str(session_dir.resolve())
    first_done, retry_done = threading.Event(), threading.Event()
    outcomes = []
    original_qualify = summary_admission.qualify_summary_job

    def reject_owner(_job, _owner, *, progress):
        progress("Fixture owner is temporarily unavailable")
        raise ValueError("fixture owner temporarily unavailable")

    monkeypatch.setattr(summary_admission, "qualify_summary_job", reject_owner)

    def first_complete(*args, **kwargs):
        outcomes.append((args, kwargs))
        first_done.set()

    try:
        assert capture.begin_postprocessing(first_complete)
        assert first_done.wait(2)
        assert outcomes[-1][0][0] is False
        assert "fixture owner temporarily unavailable" in outcomes[-1][0][1]
        pinned = json.loads((session_dir / ".active").read_text())["summary_job"]
        assert pinned["selection"]["asset"]["path"] == asset.path
        assert transcript.read_bytes() == b"transcript before failed Process\n"
        assert notes.read_bytes() == b"notes before failed Process\n"

        # Relaunch with a later mutable selection. Recovery must load the source
        # bound by the failed worker and qualify that exact asset.
        del capture._component_job_binding
        capture._session = Session.open_existing(session_dir)
        runtime._capture_component_selection = None
        runtime._capture_component_session_id = None
        later_asset = Asset(
            str(tmp_path / "later.gguf"),
            "b" * 64,
            128,
            GGUFMetadata("gemma4", "later", 2, None, 1),
        )
        with runtime._components_lock:
            runtime._component_selection = Selection(revision=5, asset=later_asset)
        cfg.SUMMARIZER_OUTPUT_BUDGET = 999
        cfg.SUMMARIZER_CHARS_PER_TOKEN = 1
        calls = []

        def verify_same_source(selected, processing_owner, progress):
            calls.append((selected, processing_owner))
            progress("Fixture owner verified the pinned source")
            return LoadReceipt(
                processing_owner.owner_id, selected.sha256, "fixture", True
            )

        def prepare(_store, _session, job, **_kwargs):
            assert job.selection.asset == asset
            assert job.selection.load_verified
            assert job.generation.output_budget == 37
            assert job.generation.chars_per_token == 6
            return object()

        monkeypatch.setattr(summary_admission, "qualify_summary_job", original_qualify)
        monkeypatch.setattr(summary_admission, "verify_with_owner", verify_same_source)
        monkeypatch.setattr(summary_versions, "prepare_pipeline_admission", prepare)
        monkeypatch.setattr(
            pipeline,
            "run_native_post_session_pipeline",
            lambda *_args, **_kwargs: SimpleNamespace(skipped=True),
        )

        def retry_complete(*args, **kwargs):
            outcomes.append((args, kwargs))
            retry_done.set()

        with monkeypatch.context() as recovery_patch:
            recovery_patch.setattr(
                runtime,
                "component_selection_snapshot",
                lambda: pytest.fail("Recovery consulted mutable selection state"),
            )
            assert capture.begin_postprocessing(retry_complete)
            assert retry_done.wait(2)

        assert outcomes[-1][0][0] is True
        assert calls == [(asset, owner)]
        assert capture._component_job_binding[1].selection.asset == asset
        assert transcript.read_bytes() == b"transcript before failed Process\n"
        assert notes.read_bytes() == b"notes before failed Process\n"
    finally:
        runtime.shutdown()


def test_recovered_invalidated_source_fails_closed_before_default_lookup(
    tmp_path, monkeypatch
) -> None:
    from scarecrow.native_runtime.summary_admission import (
        capture_summary_job,
        persist_summary_job_snapshot,
    )
    from scarecrow.summarizer.backends import GenerationSettings, SummaryJob

    session = Session(base_dir=tmp_path, name="invalidated-source")
    source = Asset(
        str(tmp_path / "invalidated.gguf"),
        "c" * 64,
        128,
        GGUFMetadata("gemma4", "invalidated", 2, None, 1),
    )
    job = SummaryJob(
        Selection(revision=9, asset=source, invalidated=True),
        GenerationSettings(32),
    )
    persist_summary_job_snapshot(session, job)
    runtime = SimpleNamespace(
        document_store=RecordingDocumentStore(tmp_path),
        component_selection_snapshot=lambda: pytest.fail(
            "Recovery rebound an invalidated source"
        ),
    )
    monkeypatch.setattr(
        "scarecrow.summarizer.gguf_discovery._discover_gguf",
        lambda *_args: pytest.fail("Recovery resolved a new default source"),
    )

    with pytest.raises(ValueError, match="Persisted summary source was invalidated"):
        capture_summary_job(
            runtime,
            SimpleNamespace(SUMMARIZER_OUTPUT_BUDGET=32, SUMMARIZER_CHARS_PER_TOKEN=4),
            Session.open_existing(session.session_dir),
            selection=None,
        )
