"""Recover an interrupted capture that never pinned a summary source.

Stop pins the summary source; a capture interrupted before Stop has none. Its
explicit Recover must reach v2 summary admission with the production default,
never a v1 checkpoint (which admission refuses) and never mutable settings.
"""

from __future__ import annotations

import json
import threading
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from scarecrow.native_runtime import (
    EventName,
    RuntimeCoordinator,
    ScarecrowHeadlessCaptureOwner,
)
from scarecrow.session import Session
from tests._native_runtime_support import command


def _mark_not_live(session: Session) -> None:
    marker = json.loads(session.active_marker_path.read_text(encoding="utf-8"))
    marker.update({"pid": 2_000_000_000, "create_time": 1.0})
    session.active_marker_path.write_text(json.dumps(marker), encoding="utf-8")


def _write_closed_wav(path: Path) -> None:
    with wave.open(str(path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16_000)
        output.writeframes(b"\0\0" * 16)


@pytest.mark.parametrize("first_admission_fails", [False, True])
def test_unpinned_interrupted_recording_recovers_through_v2_admission(
    tmp_path, monkeypatch, first_admission_fails
) -> None:
    from scarecrow.components.assets import Asset
    from scarecrow.components.gguf_metadata import GGUFMetadata
    from scarecrow.config import Config
    from scarecrow.decision_runtime import DurableDecisionAdapter
    from scarecrow.native_runtime import summary_admission, summary_versions
    from scarecrow.pipeline import NativePipelineIncompleteError, PostSessionResult

    recordings = tmp_path / "recordings"
    session = Session(base_dir=recordings)  # phaseless local-capture marker
    _write_closed_wav(session.audio_path)
    _write_closed_wav(session.audio_sys_path)
    transcript_before = session.transcript_path.read_bytes()
    checkpoint_path = session.session_dir / ".native-pipeline.json"
    marker = json.loads(session.active_marker_path.read_text(encoding="utf-8"))
    assert marker.get("phase") is None and "summary_job" not in marker
    _mark_not_live(session)
    # An earlier attempt leaves an empty journal; it holds no decisions.
    DurableDecisionAdapter().bind_session(session.session_dir)

    default_path = tmp_path / "default.gguf"
    default_asset = Asset(
        str(default_path), "d" * 64, 128, GGUFMetadata("gemma4", "default", 2, None, 1)
    )
    monkeypatch.setattr(
        "scarecrow.summarizer.gguf_discovery._discover_gguf", lambda _name: default_path
    )
    monkeypatch.setattr(
        summary_admission, "inspect_asset", lambda path, **_kwargs: default_asset
    )
    monkeypatch.setattr(
        summary_admission, "qualify_summary_job", lambda job, _owner, **_kwargs: job
    )
    admission_token = object()
    admissions: list[bool] = []

    def prepare(*_args, **_kwargs):
        assert not checkpoint_path.exists()
        admissions.append(True)
        if first_admission_fails and len(admissions) == 1:
            raise NativePipelineIncompleteError("synthetic admission failure")
        return admission_token

    monkeypatch.setattr(summary_versions, "prepare_pipeline_admission", prepare)

    def pipeline(_session, **kwargs):
        assert kwargs["summary_job"].selection.asset == default_asset
        assert kwargs["summary_admission"] is admission_token
        assert kwargs["legacy_default"] is False
        return PostSessionResult()

    monkeypatch.setattr("scarecrow.pipeline.run_native_post_session_pipeline", pipeline)

    def recover_once(request_id: str) -> dict:
        """One app launch: a fresh worker runs one explicit Recover to completion."""
        owner = ScarecrowHeadlessCaptureOwner(
            cfg=Config(DEFAULT_RECORDINGS_DIR=recordings), sys_audio=False
        )
        runtime = RuntimeCoordinator(
            capture=owner,
            decision_adapter=DurableDecisionAdapter(),
            component_processing_owner=SimpleNamespace(owner_id="synthetic-owner"),
            recordings_root=recordings,
        )
        monkeypatch.setattr(
            runtime,
            "component_selection_snapshot",
            lambda: pytest.fail("recovery read the mutable summarizer selection"),
        )
        finished = threading.Event()
        completions: list[dict] = []

        def sink(event):
            if event.name is EventName.PIPELINE_FINISHED:
                completions.append(event.payload)
                finished.set()

        runtime.bind_event_sink(sink)
        try:
            response = runtime.dispatch(
                command("recover", request_id, session_dir=session.session_dir.name)
            )
            assert response.ok, response
            assert finished.wait(3)
        finally:
            runtime.shutdown()
        assert len(completions) == 1
        return completions[0]

    if first_admission_fails:
        failed = recover_once("unpinned-recovery-1")
        assert failed["success"] is False
        assert failed["error"] == "synthetic admission failure"
        assert not checkpoint_path.exists()
        assert session.active_marker_path.exists()
        _mark_not_live(session)  # the next app launch no longer owns it

    completion = recover_once("unpinned-recovery")
    assert completion["success"] is True and completion["error"] is None
    assert completion["summary_skipped"] is False
    assert len(admissions) == (2 if first_admission_fails else 1)
    assert not checkpoint_path.exists()
    assert not session.active_marker_path.exists()
    assert session.transcript_path.read_bytes() == transcript_before
