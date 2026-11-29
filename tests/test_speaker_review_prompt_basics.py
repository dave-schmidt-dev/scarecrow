"""
prompt_for_speaker_review core interactive behavior: mapping capture, EOF, prefill from
a prior SPEAKERS note, skip-all.
"""

from __future__ import annotations

from pathlib import Path

from scarecrow.diarizer import load_speaker_overrides
from scarecrow.speaker_review import (
    prompt_for_speaker_review,
)
from tests._speaker_review_support import (
    _CapturedOutput,
    _make_library,
    _make_session_with_emb,
    _make_two_cluster_session,
    _ScriptedInput,
    _write_sidecar,
)

# ---------------------------------------------------------------------------
# Existing tests (must pass unchanged)
# ---------------------------------------------------------------------------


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


def test_review_saves_name_but_rejects_two_short_occurrences(tmp_path: Path) -> None:
    """Separated six-second turns do not pass by totaling twelve seconds."""
    events = _make_session_with_emb(
        tmp_path,
        labels=["SPEAKER_00"],
        seg1_segments=[
            {"start": 0.0, "end": 6.0, "speaker": "SPEAKER_00"},
            {"start": 7.0, "end": 13.0, "speaker": "SPEAKER_00"},
        ],
    )
    library = _make_library(tmp_path)
    out = _CapturedOutput()

    ok = prompt_for_speaker_review(
        tmp_path,
        1,
        events,
        input_fn=_ScriptedInput(["Alice"]),
        output_fn=out,
        library=library,
    )

    assert ok is True
    assert load_speaker_overrides(tmp_path) == {"SPEAKER_00": "Alice"}
    assert library.stats()["total_samples"] == 0
    assert any("12s speaking" in line for line in out.lines)


def test_review_admits_exactly_ten_seconds(tmp_path: Path) -> None:
    events = _make_session_with_emb(
        tmp_path,
        labels=["SPEAKER_00"],
        seg1_segments=[{"start": 0.0, "end": 10.0, "speaker": "SPEAKER_00"}],
    )
    library = _make_library(tmp_path)

    ok = prompt_for_speaker_review(
        tmp_path,
        1,
        events,
        input_fn=_ScriptedInput(["Alice"]),
        output_fn=_CapturedOutput(),
        library=library,
    )

    assert ok is True
    assert library.stats()["samples_per_speaker"] == {"Alice": 1}
    assert library._speakers["Alice"][0]["meta"]["duration_s"] == 10.0


def test_review_never_combines_different_speakers_for_duration(tmp_path: Path) -> None:
    events = _make_session_with_emb(
        tmp_path,
        seg1_segments=[
            {"start": 0.0, "end": 6.0, "speaker": "SPEAKER_00"},
            {"start": 7.0, "end": 13.0, "speaker": "SPEAKER_01"},
        ],
    )
    library = _make_library(tmp_path)

    ok = prompt_for_speaker_review(
        tmp_path,
        1,
        events,
        input_fn=_ScriptedInput(["Alice", "Bob"]),
        output_fn=_CapturedOutput(),
        library=library,
    )

    assert ok is True
    assert load_speaker_overrides(tmp_path) == {
        "SPEAKER_00": "Alice",
        "SPEAKER_01": "Bob",
    }
    assert library.stats()["total_samples"] == 0
