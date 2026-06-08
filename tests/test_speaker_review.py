"""Tests for the post-diarization speaker review prompt."""

from __future__ import annotations

import json
from pathlib import Path

from scarecrow.diarizer import _diarization_path, load_speaker_overrides
from scarecrow.speaker_review import prompt_for_speaker_review


def _write_sidecar(
    session_dir: Path,
    *,
    segments: list[dict],
    segment: int = 1,
    offset: int = 0,
) -> None:
    sidecar = {
        "version": 1,
        "channel": "sys",
        "segment": segment,
        "model": "test",
        "device": "cpu",
        "num_speakers_hint": None,
        "speaker_names": [],
        "mic_speaker": "Dave",
        "segment_elapsed_offset": offset,
        "wall_time_seconds": 0.0,
        "segments": segments,
    }
    path = _diarization_path(session_dir, "sys", segment)
    path.write_text(json.dumps(sidecar), encoding="utf-8")


def _make_two_cluster_session(session_dir: Path) -> list[dict]:
    """Set up a synthetic 2-cluster session and return matching events."""
    _write_sidecar(
        session_dir,
        segments=[
            {"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"},
            {"start": 5.0, "end": 12.0, "speaker": "SPEAKER_01"},
        ],
    )
    return [
        {"type": "transcript", "elapsed": 2, "text": "hello there", "source": "sys"},
        {
            "type": "transcript",
            "elapsed": 7,
            "text": "right back at you my friend",
            "source": "sys",
        },
    ]


class _ScriptedInput:
    """Replays a list of canned answers in place of input()."""

    def __init__(self, answers: list[str]) -> None:
        self._answers = list(answers)
        self.prompts: list[str] = []

    def __call__(self, prompt: str = "") -> str:
        self.prompts.append(prompt)
        if not self._answers:
            raise EOFError
        return self._answers.pop(0)


class _CapturedOutput:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def __call__(self, msg: str = "") -> None:
        self.lines.append(msg)


def test_prompt_writes_mappings_for_user_typed_names(tmp_path: Path) -> None:
    events = _make_two_cluster_session(tmp_path)
    inp = _ScriptedInput(["Mike", "Justin"])
    out = _CapturedOutput()

    ok = prompt_for_speaker_review(tmp_path, 1, events, input_fn=inp, output_fn=out)

    assert ok is True
    assert load_speaker_overrides(tmp_path) == {
        "SPEAKER_00": "Mike",
        "SPEAKER_01": "Justin",
    }


def test_prompt_returns_false_when_no_diarization(tmp_path: Path) -> None:
    out = _CapturedOutput()
    ok = prompt_for_speaker_review(
        tmp_path, 1, [], input_fn=_ScriptedInput([]), output_fn=out
    )
    assert ok is False
    assert not (tmp_path / "speakers.json").exists()


def test_prompt_skips_all_returns_false(tmp_path: Path) -> None:
    events = _make_two_cluster_session(tmp_path)
    inp = _ScriptedInput(["", ""])
    out = _CapturedOutput()

    ok = prompt_for_speaker_review(tmp_path, 1, events, input_fn=inp, output_fn=out)

    assert ok is False
    assert not (tmp_path / "speakers.json").exists()


def test_prompt_prefills_from_sp_note(tmp_path: Path) -> None:
    events = _make_two_cluster_session(tmp_path)
    events.append(
        {"type": "note", "tag": "SPEAKERS", "text": "mic:Dave sys:Mike,Justin"}
    )
    inp = _ScriptedInput(["", ""])  # Enter twice → accept suggestions
    out = _CapturedOutput()

    ok = prompt_for_speaker_review(tmp_path, 1, events, input_fn=inp, output_fn=out)

    assert ok is True
    assert load_speaker_overrides(tmp_path) == {
        "SPEAKER_00": "Mike",
        "SPEAKER_01": "Justin",
    }
    # Suggestions should appear in the prompt brackets
    assert any("[Mike]" in p for p in inp.prompts)
    assert any("[Justin]" in p for p in inp.prompts)


def test_prompt_user_can_override_prefill(tmp_path: Path) -> None:
    events = _make_two_cluster_session(tmp_path)
    events.append({"type": "note", "tag": "SPEAKERS", "text": "sys:Mike,Justin"})
    inp = _ScriptedInput(["Renamed", ""])
    out = _CapturedOutput()

    ok = prompt_for_speaker_review(tmp_path, 1, events, input_fn=inp, output_fn=out)

    assert ok is True
    saved = load_speaker_overrides(tmp_path)
    assert saved == {"SPEAKER_00": "Renamed", "SPEAKER_01": "Justin"}


def test_prompt_eof_mid_review_persists_partial(tmp_path: Path) -> None:
    events = _make_two_cluster_session(tmp_path)
    # First cluster gets a name; second raises EOFError (Ctrl+D)
    inp = _ScriptedInput(["Mike"])
    out = _CapturedOutput()

    ok = prompt_for_speaker_review(tmp_path, 1, events, input_fn=inp, output_fn=out)

    assert ok is True
    assert load_speaker_overrides(tmp_path) == {"SPEAKER_00": "Mike"}


def test_prompt_lists_sample_utterances(tmp_path: Path) -> None:
    events = _make_two_cluster_session(tmp_path)
    inp = _ScriptedInput(["A", "B"])
    out = _CapturedOutput()

    prompt_for_speaker_review(tmp_path, 1, events, input_fn=inp, output_fn=out)

    output_text = "\n".join(out.lines)
    assert "hello there" in output_text
    assert "right back at you my friend" in output_text


def test_prompt_cluster_with_no_text_still_named(tmp_path: Path) -> None:
    _write_sidecar(
        tmp_path,
        segments=[
            {"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"},
            {"start": 5.0, "end": 12.0, "speaker": "SPEAKER_01"},
        ],
    )
    # Only one event matching SPEAKER_00
    events = [
        {"type": "transcript", "elapsed": 2, "text": "hi", "source": "sys"},
    ]
    inp = _ScriptedInput(["Mike", "Unknown"])
    out = _CapturedOutput()

    ok = prompt_for_speaker_review(tmp_path, 1, events, input_fn=inp, output_fn=out)
    assert ok is True
    saved = load_speaker_overrides(tmp_path)
    assert saved == {"SPEAKER_00": "Mike", "SPEAKER_01": "Unknown"}
    output_text = "\n".join(out.lines)
    assert "(no transcript text matched this cluster)" in output_text
