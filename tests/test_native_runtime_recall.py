"""Speaker-recall hint lookup across prior sessions."""

from __future__ import annotations

import json

from scarecrow.native_runtime import (
    RuntimeCoordinator,
    ScarecrowHeadlessCaptureOwner,
)
from tests._native_runtime_support import (
    _HeadlessBatch,
    _HeadlessResource,
    _HeadlessTranscriber,
    command,
)


def _recall_owner(recordings_root) -> tuple[ScarecrowHeadlessCaptureOwner, object]:
    """A real headless owner whose recordings root is *recordings_root*."""
    from scarecrow.config import Config

    cfg = Config()
    cfg.DEFAULT_RECORDINGS_DIR = recordings_root
    owner = ScarecrowHeadlessCaptureOwner(
        cfg=cfg,
        transcriber=_HeadlessTranscriber(),
        mic_tap_handle=type("Tap", (), {"sample_rate": 48_000})(),
        sys_audio=False,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
    )
    return owner, RuntimeCoordinator(capture=owner)


def test_speaker_recall_returns_prior_same_tag_hint(tmp_path) -> None:
    from scarecrow.diarizer import save_speaker_overrides

    root = tmp_path / "recordings"
    root.mkdir()
    prior = root / "2026-01-08_10-00-00_itn260-week3"
    prior.mkdir()
    save_speaker_overrides(prior, {"SPEAKER_00": "Dr. Smith", "SPEAKER_01": "Jane"})

    _owner, runtime = _recall_owner(root)
    started = runtime.dispatch(
        command("start", session_name="2026-01-15_10-00-00_itn260-week4")
    )
    assert started.ok
    assert started.payload["result"] == str(root / "2026-01-15_10-00-00_itn260-week4")

    recalled = runtime.dispatch(command("speaker_recall", "recall-1"))

    assert recalled.ok
    # The leading "/sp " prefix is stripped so a native editor receives names.
    assert recalled.payload == {
        "hint": 'sys:"Dr. Smith",Jane',
        "prior_session": "2026-01-08_10-00-00_itn260-week3",
    }

    # Recall is equally available while paused.
    assert runtime.dispatch(command("pause", "pause")).ok
    assert runtime.dispatch(command("speaker_recall", "recall-2")).payload == (
        recalled.payload
    )


def test_speaker_recall_without_a_matching_prior_session_is_null(tmp_path) -> None:
    from scarecrow.diarizer import save_speaker_overrides

    root = tmp_path / "recordings"
    root.mkdir()
    other_class = root / "2026-01-08_10-00-00_bio101-lab2"
    other_class.mkdir()
    save_speaker_overrides(other_class, {"SPEAKER_00": "Someone Else"})

    _owner, runtime = _recall_owner(root)
    assert runtime.dispatch(
        command("start", session_name="2026-01-15_10-00-00_itn260-week4")
    ).ok

    recalled = runtime.dispatch(command("speaker_recall", "recall-miss"))

    assert recalled.ok
    assert recalled.payload == {"hint": None, "prior_session": None}


def test_speaker_recall_falls_back_to_raw_note_when_speakers_json_is_malformed(
    tmp_path,
) -> None:
    """A corrupt ``speakers.json`` degrades to the raw ``/sp`` note, not an error.

    ``load_speaker_overrides`` already swallows the JSON decode error and
    returns ``None``; this proves the owner's recall wiring actually takes
    that fallback branch end-to-end rather than surfacing the null result.
    """
    root = tmp_path / "recordings"
    root.mkdir()
    prior = root / "2026-01-08_10-00-00_itn260-week3"
    prior.mkdir()
    (prior / "speakers.json").write_text("{not valid json", encoding="utf-8")
    (prior / "transcript.jsonl").write_text(
        json.dumps(
            {"type": "note", "tag": "SPEAKERS", "text": 'mic:Dave sys:"Dr. Smith"'}
        )
        + "\n",
        encoding="utf-8",
    )

    _owner, runtime = _recall_owner(root)
    assert runtime.dispatch(
        command("start", session_name="2026-01-15_10-00-00_itn260-week4")
    ).ok

    recalled = runtime.dispatch(command("speaker_recall", "recall-malformed"))

    assert recalled.ok
    assert recalled.payload == {
        "hint": 'mic:Dave sys:"Dr. Smith"',
        "prior_session": "2026-01-08_10-00-00_itn260-week3",
    }


def test_speaker_recall_is_state_gated_and_null_on_the_null_owner() -> None:
    runtime = RuntimeCoordinator()

    idle = runtime.dispatch(command("speaker_recall", "recall-idle"))
    assert not idle.ok and idle.error_code.value == "invalid_state"

    assert runtime.dispatch(command("start")).ok
    recording = runtime.dispatch(command("speaker_recall", "recall-null"))
    assert recording.ok
    assert recording.payload == {"hint": None, "prior_session": None}

    assert runtime.dispatch(command("stop", "stop-recall")).ok
    stopped = runtime.dispatch(command("speaker_recall", "recall-stopped"))
    assert not stopped.ok and stopped.error_code.value == "invalid_state"
