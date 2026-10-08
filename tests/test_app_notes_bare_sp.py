"""Native speaker recall and explicit commit; editor prefill/Enter are retired."""

from __future__ import annotations

import json
from pathlib import Path

from scarecrow.native_runtime import CommandName, RuntimeCommand, RuntimeState
from tests.helpers import _read_jsonl
from tests.native_pipeline_harness import native_pipeline


def _command(owner, name, **payload):
    return owner._runtime.dispatch(RuntimeCommand(name, name.value, payload))


def _prior(base, *, mappings=None):
    prior = base / "2026-01-14_10-00-00_itn260-week1"
    prior.mkdir()
    events = [
        {
            "type": "note",
            "tag": "SPEAKERS",
            "elapsed": 5,
            "timestamp": "2026-01-14T10:00:05",
            "text": "sys:Dr. Smith",
        },
        {"type": "session_end", "timestamp": "2026-01-14T10:01:00"},
    ]
    (prior / "transcript.jsonl").write_text(
        "" if mappings else "\n".join(map(json.dumps, events)) + "\n",
        encoding="utf-8",
    )
    if mappings:
        (prior / "speakers.json").write_text(
            json.dumps({"version": 1, "mappings": mappings}), encoding="utf-8"
        )
    return prior


async def test_bare_sp_with_match_prefills_input_and_does_not_write_note(
    tmp_path: Path,
) -> None:
    """Recall returns the actual hint without a SPEAKERS append; prefill retired."""
    prior = _prior(tmp_path)
    async with native_pipeline(
        with_runtime=True,
        recordings_dir=tmp_path,
        session_name="2026-01-15_10-00-00_itn260-week2",
    ) as owner:
        session = owner.session
        before = session.transcript_path.read_bytes()
        response = _command(owner, CommandName.SPEAKER_RECALL)
        assert response.ok and "Dr. Smith" in response.payload["hint"]
        assert response.payload["prior_session"] == prior.name
        assert session.transcript_path.read_bytes() == before
        assert owner._runtime.state is RuntimeState.RECORDING
        speaker_events = [
            e
            for e in _read_jsonl(session.transcript_path)
            if e.get("tag") == "SPEAKERS"
        ]
        assert len(speaker_events) == 0, "bare recall must NOT write a SPEAKERS note"


async def test_bare_sp_no_match_clears_input_and_does_not_prefill(
    tmp_path: Path,
) -> None:
    """No match returns a null hint without writing; input clearing retired."""
    async with native_pipeline(
        with_runtime=True,
        recordings_dir=tmp_path,
        session_name="2026-01-15_10-00-00_itn260-week1",
    ) as owner:
        before = owner.session.transcript_path.read_bytes()
        response = _command(owner, CommandName.SPEAKER_RECALL)
        assert response.ok
        assert response.payload == {"hint": None, "prior_session": None}
        assert owner.session.transcript_path.read_bytes() == before
        speaker_events = [
            e
            for e in _read_jsonl(owner.session.transcript_path)
            if e.get("tag") == "SPEAKERS"
        ]
        assert len(speaker_events) == 0


async def test_bare_sp_second_enter_commits_speakers_note(tmp_path: Path) -> None:
    """Explicit SPEAKER command commits recalled names; second Enter retired."""
    _prior(tmp_path)
    async with native_pipeline(
        with_runtime=True,
        recordings_dir=tmp_path,
        session_name="2026-01-15_10-00-00_itn260-week2",
    ) as owner:
        recalled = _command(owner, CommandName.SPEAKER_RECALL)
        assert recalled.ok and "Dr. Smith" in recalled.payload["hint"]
        assert not [
            e
            for e in _read_jsonl(owner.session.transcript_path)
            if e.get("tag") == "SPEAKERS"
        ]
        assert _command(owner, CommandName.SPEAKER, text=recalled.payload["hint"]).ok
        speaker_events = [
            e
            for e in _read_jsonl(owner.session.transcript_path)
            if e.get("tag") == "SPEAKERS"
        ]
        assert len(speaker_events) == 1, "explicit commit must write one SPEAKERS note"
        assert "Dr. Smith" in speaker_events[0].get("text", "")
        assert speaker_events[0]["source"] == "native"


async def test_bare_sp_speakers_json_multiword_round_trips_end_to_end(
    tmp_path: Path,
) -> None:
    """Quote-safe actual recall→SPEAKER→JSONL parsing preserves multiword names."""
    from scarecrow.diarizer import parse_speakers_note

    _prior(tmp_path, mappings={"SPEAKER_00": "Dr. Smith", "SPEAKER_01": "Jane"})
    async with native_pipeline(
        with_runtime=True,
        recordings_dir=tmp_path,
        session_name="2026-01-15_10-00-00_itn260-week2",
    ) as owner:
        recalled = _command(owner, CommandName.SPEAKER_RECALL)
        assert recalled.ok and 'sys:"Dr. Smith"' in recalled.payload["hint"]
        assert _command(owner, CommandName.SPEAKER, text=recalled.payload["hint"]).ok
        speaker_events = [
            e
            for e in _read_jsonl(owner.session.transcript_path)
            if e.get("tag") == "SPEAKERS"
        ]
        assert len(speaker_events) == 1
        info = parse_speakers_note(speaker_events[0]["text"])
        assert set(info.sys_speakers) == {"Dr. Smith", "Jane"}
        assert info.mic_speakers == []


async def test_bare_sp_no_session_does_not_crash(tmp_path: Path) -> None:
    """Native idle recall is a typed refusal with no session or hardware opens."""
    async with native_pipeline(
        with_runtime=True, recordings_dir=tmp_path, start=False
    ) as owner:
        response = _command(owner, CommandName.SPEAKER_RECALL)
        assert not response.ok and response.error_code.value == "invalid_state"
        assert owner.session is owner.audio_recorder is owner.aec_capture is None
        assert owner._runtime.state is RuntimeState.IDLE
