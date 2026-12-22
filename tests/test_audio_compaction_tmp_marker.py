"""Temporary files block compaction until a recording is finished."""

import pytest

import scarecrow.session.audio_compaction as ac
from tests.test_audio_compaction import _make_session


@pytest.mark.parametrize("marker", ["audio.wav.tmp", "x.tmp", ".scarecrow/x.tmp"])
def test_tmp_marker_blocks_compaction(tmp_path, marker):
    recording = _make_session(tmp_path)
    path = recording / marker
    path.parent.mkdir(exist_ok=True)
    path.touch()

    assert ac._session_eligibility(recording) == "unfinished audio marker"
    result = ac.compact_recording(recording)
    assert result.compacted == ()
    assert result.skipped == {"audio": "unfinished audio marker"}
    assert (recording / "audio.wav").exists()
    assert not (recording / "audio.flac").exists()


def test_turn_journal_marker_of_a_recovered_recording_does_not_block(tmp_path):
    recording = _make_session(tmp_path)
    (recording / "archive_turn_spans.jsonl.incomplete").write_text("writer active\n")

    assert ac.compact_recording(recording).compacted == ("audio",)


def test_recording_without_tmp_marker_compacts(tmp_path):
    recording = _make_session(tmp_path)

    result = ac.compact_recording(recording)
    assert result.compacted == ("audio",)
    assert not (recording / "audio.wav").exists()
    assert (recording / "audio.flac").is_file()
