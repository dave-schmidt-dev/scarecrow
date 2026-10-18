"""A failed diarization is a warning, never a completed checkpoint (audit R3).

Before the fix both native adapters checkpointed ``diarize`` as completed
after an exception, so a resumed run skipped it and the recording kept no
speaker labels forever, with only a plain status line to show for it.
"""

from __future__ import annotations

import json

from scarecrow.native_runtime import summary_versions
from tests.test_legacy_summary_producers import native, producer  # noqa: F401
from tests.test_processing_steps import native_owner  # noqa: F401

MESSAGE = "Diarization failed; continuing without speaker labels"


def _explode(*_args, **_kwargs):
    raise RuntimeError("synthetic diarization crash")


def test_qualified_pipeline_does_not_checkpoint_failed_diarization(
    native_owner,  # noqa: F811
    monkeypatch,
    caplog,
) -> None:
    writes: list[list[str]] = []
    real_atomic_json = summary_versions.atomic_json

    def recording_atomic_json(path, value):
        writes.append(list(value.get("completed", [])))
        return real_atomic_json(path, value)

    warnings: list[str] = []

    def emit_status(message, *, warning=False, **_payload):
        if warning:
            warnings.append(message)

    monkeypatch.setattr(summary_versions, "atomic_json", recording_atomic_json)
    monkeypatch.setattr("scarecrow.diarizer.diarize_session", _explode)
    native_owner.owner._runtime.emit_status = emit_status

    (success, error), _ = native_owner.start()

    assert (success, error) == (True, None)  # the summary still completes
    assert writes and "summarize" in writes[-1]
    assert all("diarize" not in completed for completed in writes)
    assert MESSAGE in warnings
    assert any(r.exc_info and r.exc_info[0] is RuntimeError for r in caplog.records), (
        "the diarization exception was not logged"
    )


def test_legacy_pipeline_does_not_checkpoint_failed_diarization(
    producer,  # noqa: F811
    monkeypatch,
) -> None:
    session, _backend = producer
    warnings: list[str] = []

    def progress(message, *, warning=False):
        if warning:
            warnings.append(message)

    monkeypatch.setattr("scarecrow.diarizer.diarize_session", _explode)
    result = native(session, progress_callback=progress)

    assert result.summary_path.is_file()
    checkpoint = json.loads((session.session_dir / ".native-pipeline.json").read_text())
    assert "diarize" not in checkpoint["completed"]
    assert "summarize" in checkpoint["completed"]
    assert any(message.startswith(MESSAGE) for message in warnings)


def test_a_clean_no_op_diarization_is_still_checkpointed(
    producer,  # noqa: F811
) -> None:
    session, _backend = producer  # the fixture's diarize_session returns False
    native(session)
    checkpoint = json.loads((session.session_dir / ".native-pipeline.json").read_text())
    assert "diarize" in checkpoint["completed"]


def _real_diarization_that_fails_to_load(monkeypatch, session_dir) -> None:
    """Run the real ``diarize_session``; only the model load fails inside it."""
    from scarecrow.diarizer.events import read_events
    from scarecrow.diarizer.session_run import diarize_session

    def failed_load(*_args, **_kwargs):
        raise OSError("synthetic model load failure")

    events = [
        {"type": "note", "tag": "SPEAKERS", "text": "", "elapsed": 0},
        {"type": "transcript", "source": "mic", "text": "Hello", "elapsed": 1},
    ]
    (session_dir / "transcript.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events)
    )
    monkeypatch.setattr("scarecrow.diarizer.diarize_session", diarize_session)
    monkeypatch.setattr("scarecrow.diarizer.read_events", read_events)
    monkeypatch.setattr("scarecrow.diarizer._load_pipeline", failed_load)


def test_legacy_pipeline_retries_an_internal_diarization_failure(
    producer,  # noqa: F811
    monkeypatch,
) -> None:
    session, _backend = producer
    _real_diarization_that_fails_to_load(monkeypatch, session.session_dir)
    warnings: list[str] = []

    def progress(message, *, warning=False):
        if warning:
            warnings.append(message)

    native(session, progress_callback=progress)
    checkpoint = json.loads((session.session_dir / ".native-pipeline.json").read_text())
    assert "diarize" not in checkpoint["completed"]
    assert "summarize" in checkpoint["completed"]
    assert any(message.startswith(MESSAGE) for message in warnings)


def test_qualified_pipeline_retries_an_internal_diarization_failure(
    native_owner,  # noqa: F811
    monkeypatch,
) -> None:
    writes: list[list[str]] = []
    real_atomic_json = summary_versions.atomic_json

    def recording_atomic_json(path, value):
        writes.append(list(value.get("completed", [])))
        return real_atomic_json(path, value)

    monkeypatch.setattr(summary_versions, "atomic_json", recording_atomic_json)
    _real_diarization_that_fails_to_load(monkeypatch, native_owner.session.session_dir)

    (success, error), _ = native_owner.start()

    assert (success, error) == (True, None)
    assert writes and "summarize" in writes[-1]
    assert all("diarize" not in completed for completed in writes)
