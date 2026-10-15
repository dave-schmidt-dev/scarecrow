"""Actual default producer paths with synthetic backends; no capture or models."""

import hashlib
import json
import threading
from types import SimpleNamespace

import pytest

from scarecrow import summarizer
from scarecrow.legacy_summary import native_pipeline, postprocess
from scarecrow.legacy_summary.pipeline import (
    compress_legacy_audio as preserving_compress,
)
from scarecrow.legacy_summary.pipeline import (
    deliberate_legacy_default,
)
from scarecrow.pipeline import (
    FinalizedArtifact,
    NativePipelineControlRequestedError,
    NativePipelineIncompleteError,
    run_finalized_artifact_pipeline,
    run_native_post_session_pipeline,
)
from scarecrow.summarizer import (
    summarize_session as real_summary,
)
from scarecrow.summarizer import (
    summarize_session_segments as real_segments,
)


class FakeBackend:
    name = "fake-configured"
    footer_info = "synthetic"

    def __init__(self):
        self.calls = []

    def load(self):
        pass

    def close(self):
        pass

    def generate(self, system, user):
        self.calls.append(user)
        return "## Summary\nSynthetic producer body.\n", 5


class FakeSession:
    def __init__(self, path):
        self.session_dir = path
        self.phases = []
        self.released = 0

    def stamp_active_phase(self, phase):
        self.phases.append(phase)

    def release_active_marker(self):
        self.released += 1

    def finalize_rename(self):
        pass

    def audio_path_for_segment(self, _segment):
        return self.session_dir / "audio.wav"

    def audio_sys_path_for_segment(self, _segment):
        return self.session_dir / "audio_sys.wav"

    def compress_audio_segment(self, _segment):
        pytest.fail("destructive compression called")

    compress_sys_audio_segment = compress_audio_segment


@pytest.fixture
def producer(tmp_path, monkeypatch):
    monkeypatch.setattr(summarizer, "summarize_session", real_summary)
    monkeypatch.setattr(summarizer, "summarize_session_segments", real_segments)
    directory = tmp_path / "recording"
    directory.mkdir()
    event = dict(type="transcript", source="mic", text="Original source", elapsed=1)
    (directory / "transcript.jsonl").write_text(json.dumps(event) + "\n")
    (directory / "audio.wav").write_bytes(b"synthetic original, never decoded")
    backend = FakeBackend()
    monkeypatch.setattr(summarizer, "_create_backend", lambda *_a, **k: backend)
    monkeypatch.setattr("scarecrow.diarizer.diarize_session", lambda *_a, **k: False)
    monkeypatch.setattr(
        "scarecrow.speaker_review.review_speakers_with_decisions", lambda *_a, **k: None
    )
    monkeypatch.setattr(
        "scarecrow.legacy_summary.pipeline.compress_legacy_audio", lambda *_a: None
    )
    monkeypatch.setattr(native_pipeline, "compress_legacy_audio", lambda *_a: None)
    monkeypatch.setattr(postprocess, "_render_html_report", lambda *_a, **k: None)
    monkeypatch.setattr(postprocess, "_generate_pdf", lambda *_a, **k: True)
    monkeypatch.setattr(
        "scarecrow.html_report.render_session_report",
        lambda root, **kw: (root / "summary.html").write_text("synthetic HTML"),
    )
    monkeypatch.setattr("scarecrow.config.OBSIDIAN_VAULT_DIR", None)
    monkeypatch.setattr(
        "scarecrow.recording_voice_assignments.consumer_projection",
        lambda *_a: pytest.fail("canonical corrections mixed into legacy"),
    )
    return FakeSession(directory), backend


def original_hashes(session):
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in session.session_dir.iterdir()
        if p.is_file() and p.name.startswith(("audio", "transcript", "summary"))
    }


def decision(kind, *args, **kwargs):
    return SimpleNamespace(
        accepted=True, note=None, value={"tasks": []} if kind == "task" else "accept"
    )


def native(session, **kwargs):
    return run_native_post_session_pipeline(
        session,
        n_segments=1,
        sys_audio_enabled=False,
        cfg=SimpleNamespace(OBSIDIAN_VAULT_DIR=None),
        request_decision=decision,
        progress_callback=kwargs.pop("progress_callback", lambda msg: None),
        **kwargs,
    )


def test_native_default_checkpoint_actual_derivative_recovery_and_repeat(producer):
    session, backend = producer
    statuses = []
    before = original_hashes(session)
    result = native(session, progress_callback=statuses.append)
    assert result.summary_path.is_file()
    assert result.summary_path.parent != session.session_dir
    checkpoint = session.session_dir / ".native-pipeline.json"
    value = json.loads(checkpoint.read_text())
    assert value["provenance"] == "unknown-legacy"
    assert session.session_dir / value["summary_path"] == result.summary_path
    assert (
        value["summary_sha256"]
        == hashlib.sha256(result.summary_path.read_bytes()).hexdigest()
    )
    assert str(result.summary_path) in statuses[-1]
    assert all(original_hashes(session)[k] == v for k, v in before.items())
    original = original_hashes(session)
    count = len(backend.calls)
    recovered = native(session)
    assert recovered.summary_path == result.summary_path
    assert len(backend.calls) == count
    checkpoint.unlink()
    repeated = native(session)
    assert repeated.summary_path != result.summary_path
    assert original_hashes(session) == original
    assert not (session.session_dir / "summary_versions").exists()


def test_explicit_binding_and_qualified_recovery_never_configured_fallback(producer):
    session, backend = producer
    for fields in (
        {"summary_job": object()},
        {"summary_admission": object()},
        {"admission_error": "invalid selection"},
    ):
        assert not deliberate_legacy_default(session, **fields)
        with pytest.raises(
            (NativePipelineIncompleteError, ValueError, AttributeError, TypeError)
        ):
            native(session, **fields)
    checkpoint = session.session_dir / ".native-pipeline.json"
    checkpoint.write_text(json.dumps({"version": 2, "admission": {"id": "qualified"}}))
    raw = checkpoint.read_bytes()
    assert not deliberate_legacy_default(session)
    with pytest.raises((NativePipelineIncompleteError, ValueError)):
        native(session)
    assert checkpoint.read_bytes() == raw
    assert backend.calls == []


@pytest.mark.parametrize(
    "selection",
    [
        SimpleNamespace(asset=object()),
        SimpleNamespace(asset=None, invalidated=True),
        SimpleNamespace(asset=None, receipt=object()),
    ],
)
def test_invalidated_or_explicit_selection_is_not_default(producer, selection):
    session, backend = producer
    assert not deliberate_legacy_default(session, selection=selection)
    assert backend.calls == []


def test_native_control_preserves_checkpoint_and_never_generates(producer):
    session, backend = producer
    before = original_hashes(session)
    with pytest.raises(NativePipelineControlRequestedError) as raised:
        native(session, processing_control=lambda: "skip")
    assert raised.value.action == "skip"
    assert backend.calls == [] and original_hashes(session) == before


def test_actual_cli_and_finalized_consumer_preserve_originals(producer):
    from scarecrow.__main__ import _summarize_existing_session

    session, backend = producer
    first = _summarize_existing_session(
        session.session_dir, n_segments=1, backend=None, model=None
    )
    before = original_hashes(session)
    result = run_finalized_artifact_pipeline(
        FinalizedArtifact(session, 1, False, False)
    )
    assert result.summary_path.is_file() and result.summary_path != first
    assert original_hashes(session) == before and session.released == 1
    assert len(backend.calls) == 2


async def test_actual_tui_post_exit_consumer_preserves_originals(producer):
    """Native post-session worker replaces the planned-retired TUI exit driver."""
    from unittest.mock import patch

    from scarecrow.native_runtime import CommandName, RuntimeCommand
    from tests._native_runtime_support import _MIC_AMPLITUDE
    from tests.native_pipeline_harness import (
        inject_mic_burst,
        is_transcript,
        wait_for_event,
    )
    from tests.native_pipeline_harness import (
        native_pipeline as actual_pipeline,
    )

    _, backend = producer
    async with actual_pipeline(with_runtime=True) as owner:
        session, runtime = owner.session, owner._runtime
        inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE)
        assert await wait_for_event(owner, is_transcript("mic")) is not None
        assert runtime.dispatch(RuntimeCommand(CommandName.STOP, "stop")).ok
        assert session._finalized and session.active_marker_path.exists()
        summarizer.summarize_session(session.session_dir)
        before = original_hashes(session)
        assert deliberate_legacy_default(
            session, selection=runtime.component_selection_snapshot()
        )
        completed, event, workers = [], threading.Event(), []
        generate = backend.generate

        def observed_generate(*args):
            workers.append(threading.current_thread())
            return generate(*args)

        def finished(*args, **kwargs):
            completed.append((args, kwargs))
            event.set()

        with (
            patch.object(runtime, "request_decision", side_effect=decision),
            patch.object(backend, "generate", side_effect=observed_generate),
            patch.object(
                session, "release_active_marker", wraps=session.release_active_marker
            ) as release,
        ):
            try:
                assert owner.begin_postprocessing(finished)
                assert event.wait(5.0)
                assert completed[0][0] == (True, None)
                checkpoint = json.loads(
                    (session.session_dir / ".native-pipeline.json").read_text()
                )
                summary_path = session.session_dir / checkpoint["summary_path"]
                assert (
                    summary_path.is_file()
                    and summary_path.parent != session.session_dir
                )
                assert checkpoint["provenance"] == "unknown-legacy"
                assert original_hashes(session) == before
                release.assert_called_once_with()
                assert not session.active_marker_path.exists()
                assert not owner.post_processing_pending
                assert len(backend.calls) == 2
                assert any(
                    str(summary_path) in str(e.payload) for e in runtime.drain_events()
                )
                assert not (session.session_dir / "summary_versions").exists()
            finally:
                for worker in set(workers):
                    worker.join(timeout=2.0)
                    assert not worker.is_alive()


@pytest.mark.parametrize("selected", ["empty", "invalidated", "unqualified"])
def test_actual_capture_worker_default_stop_status_and_marker(
    producer, selected, monkeypatch
):
    from scarecrow.capture_executor import CaptureExecutor
    from scarecrow.capture_executor.postprocessing import PostprocessingMixin
    from scarecrow.capture_preferences import CapturePreferencesStore
    from scarecrow.native_runtime import summary_admission

    session, backend = producer
    statuses, completed = [], []
    event = threading.Event()
    from scarecrow.components.settings_store import Selection

    empty = Selection(
        asset=object() if selected == "unqualified" else None,
        invalidated=selected == "invalidated",
    )
    monkeypatch.setattr(
        summary_admission,
        "persist_summary_job_snapshot",
        lambda *_args: None,
    )
    runtime = SimpleNamespace(
        component_processing_owner=None,
        component_selection_snapshot=lambda: empty,
        document_store=None,
        decision_adapter=SimpleNamespace(),
        request_decision=decision,
        emit_status=lambda msg, **kw: statuses.append(msg),
    )

    class Executor(PostprocessingMixin, CaptureExecutor):
        @property
        def post_processing_pending(self):
            return self._post_processing_pending

        def processing_control(self):
            return None

    owner = Executor(
        preferences_store=CapturePreferencesStore(
            session.session_dir.parent / "worker-prefs.json"
        )
    )
    owner._session, owner._runtime = session, runtime
    owner._lock = threading.RLock()
    owner._post_processing_pending = owner._postprocessing_resumable = True
    owner._pipeline_thread = None
    owner._pipeline_retry_requested = False
    owner._segment, owner._sys_audio, owner.skip_summary = 1, False, False
    owner._default_cfg = lambda: SimpleNamespace(
        OBSIDIAN_VAULT_DIR=None,
        SUMMARIZER_OUTPUT_BUDGET=128,
        SUMMARIZER_CHARS_PER_TOKEN=4,
    )

    def finished(*args, **kwargs):
        completed.append((args, kwargs))
        event.set()

    assert owner.begin_postprocessing(finished)
    assert event.wait(5)
    if selected != "empty":
        assert completed[0][0][0] is False
        assert "immutable admission" in completed[0][0][1]
        assert not backend.calls and session.released == 0
        assert owner.post_processing_pending
        return
    assert completed[0][0] == (True, None)
    assert session.released == 1 and not owner.post_processing_pending
    checkpoint = json.loads((session.session_dir / ".native-pipeline.json").read_text())
    assert str(session.session_dir / checkpoint["summary_path"]) in statuses[-1]
    assert backend.calls


@pytest.mark.parametrize("subtype", ["PCM_16", "PCM_24", "FLOAT"])
def test_preserving_compression_subtype_chunks_and_qualified_hook(
    producer, monkeypatch, subtype
):
    import numpy as np
    import soundfile

    from scarecrow.native_runtime.summary_versions import run_native_pipeline

    session, backend = producer
    source = session.audio_path_for_segment(1)
    real_sound_file = soundfile.SoundFile
    with real_sound_file(
        source, "w", samplerate=16000, channels=1, subtype=subtype
    ) as audio:
        audio.write(np.zeros((70000, 1), dtype="float32"))
    raw = source.read_bytes()
    writes, options, messages = [], [], []

    class SoundFile:
        """Observe bounded chunks while preserving real extent/format verification."""

        def __init__(self, path, mode=None, **kwargs):
            self.file = real_sound_file(path, mode=mode or "r", **kwargs)
            if mode == "w":
                options.append(kwargs)

        def __getattr__(self, name):
            return getattr(self.file, name)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.file.close()

        def __len__(self):
            return len(self.file)

        def read(self, frames, **kwargs):
            assert frames == 65536 and kwargs["dtype"] == "int32"
            return self.file.read(frames, **kwargs)

        def write(self, chunk):
            writes.append(len(chunk))
            self.file.write(chunk)

    monkeypatch.setattr(soundfile, "SoundFile", SoundFile)
    monkeypatch.setattr(
        "scarecrow.legacy_summary.pipeline.compress_legacy_audio", preserving_compress
    )
    path = preserving_compress(session.session_dir, source, messages.append)
    assert source.read_bytes() == raw
    if subtype == "FLOAT":
        assert path is None and not writes
        assert "unavailable" in messages[-1]
    else:
        assert path.is_file() and path.parent != session.session_dir
        assert writes == [65536, 4464]
        assert options[-1]["subtype"] == subtype
        assert any("65536/70000" in msg for msg in messages)
    # The qualified adapter's quick-stop branch reaches the exact amended hook,
    # without an admission/backend or any real audio operation.
    result = run_native_pipeline(
        session,
        n_segments=1,
        sys_audio_enabled=False,
        cfg=SimpleNamespace(OBSIDIAN_VAULT_DIR=None),
        request_decision=decision,
        progress_callback=messages.append,
        skip_summary=True,
    )
    assert result.skipped and source.read_bytes() == raw and not backend.calls


def test_real_qualified_admission_without_owner_never_discovers_legacy(
    tmp_path, monkeypatch
):
    from scarecrow.native_runtime.summary_versions import prepare_pipeline_admission
    from tests.test_summary_requests import synthetic

    store, directory, job = synthetic(tmp_path)
    session = FakeSession(directory)
    admission = prepare_pipeline_admission(store, session, job, context_budget=4096)
    before = original_hashes(session)
    monkeypatch.setattr(
        summarizer,
        "_create_backend",
        lambda *_a, **k: pytest.fail(
            "qualified owner missing silently discovered legacy"
        ),
    )
    with pytest.raises(NativePipelineIncompleteError, match="qualified existing owner"):
        native(
            session, summary_job=job, summary_admission=admission, document_store=store
        )
    assert original_hashes(session) == before
