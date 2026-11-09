"""Synthetic quote-to-source playback regressions (no audio device or personal data)."""

import json
from types import SimpleNamespace

import numpy as np
import soundfile as sf

from scarecrow.speaker_bootstrap.sidecars import _extract_segment_cluster_samples
from scarecrow.speaker_review_audio import SpeakerReviewAudio
from tests._speaker_review_support import _write_sidecar


def session(tmp_path):
    sf.write(
        tmp_path / "audio_sys.wav", np.linspace(-0.5, 0.5, 8000), 1000, subtype="PCM_16"
    )
    _write_sidecar(
        tmp_path,
        segments=[
            {"start": 0.0, "end": 3.0, "speaker": "SPEAKER_00"},
            {"start": 4.0, "end": 7.0, "speaker": "SPEAKER_00"},
        ],
    )
    events = [
        {
            "type": "transcript",
            "source": "sys",
            "elapsed": 1,
            "text": "first short line",
        },
        {
            "type": "transcript",
            "source": "sys",
            "elapsed": 5,
            "text": "the second and longer sample line",
        },
    ]
    (tmp_path / "transcript.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in events)
    )
    return events, _extract_segment_cluster_samples(tmp_path, 1, events)[1][
        "SPEAKER_00"
    ]


def test_each_legacy_quote_keeps_its_own_diarized_excerpt(tmp_path):
    _, info = session(tmp_path)
    before = (tmp_path / "audio_sys.wav").read_bytes()
    samples = SpeakerReviewAudio(tmp_path).samples(info, 1)
    assert info["samples"][0] == "the second and longer sample line"
    assert [s["ranges"][0]["start_s"] for s in samples] == [4.0, 0.0]
    assert [s["ranges"][0]["end_s"] for s in samples] == [7.0, 3.0]
    assert all(s["kind"] == "excerpt" for s in samples)
    assert all(s["ranges"][0]["file"] == "audio_sys.wav" for s in samples)
    assert (tmp_path / "audio_sys.wav").read_bytes() == before


def test_exact_map_uses_quote_turn_not_elapsed_or_longest_occurrence(
    tmp_path, monkeypatch
):
    _, info = session(tmp_path)
    reader = SpeakerReviewAudio(tmp_path)
    # Corrected projections can add attribution fields without changing the quote.
    info["sample_events"][0]["event"] = dict(
        info["sample_events"][0]["event"], speaker="Synthetic"
    )
    ranges = {"line-0": [(0.2, 0.8)], "line-1": [(4.4, 4.8), (5.1, 5.4)]}
    reader.audio_map = SimpleNamespace(
        available=True,
        _registry={},
        turn=lambda key: {
            "source": "sys",
            "status": "exact",
            "ranges": [
                {
                    "audio_asset_id": "audio_sys",
                    "sample_rate": 1000,
                    "start_frame": int(a * 1000),
                    "end_frame": int(b * 1000),
                }
                for a, b in ranges[key]
            ],
        },
    )
    monkeypatch.setattr(
        "scarecrow.session.archive_spans.resolve_archive_asset",
        lambda *_: tmp_path / "audio_sys.wav",
    )
    samples = reader.samples(info, 1)
    assert [s["kind"] for s in samples] == ["quote", "quote"]
    assert [(v["start_s"], v["end_s"]) for v in samples[0]["ranges"]] == [
        (4.4, 4.8),
        (5.1, 5.4),
    ]
    assert samples[1]["ranges"][0]["start_s"] == 0.2
    # The claimed range selects different PCM from the other quote.
    audio, rate = sf.read(tmp_path / "audio_sys.wav")
    assert np.mean(audio[int(4.4 * rate) : int(4.8 * rate)]) > np.mean(audio[200:800])


def test_unavailable_audio_preserves_quote_positions(tmp_path):
    _, info = session(tmp_path)
    (tmp_path / "audio_sys.wav").unlink()
    assert SpeakerReviewAudio(tmp_path).samples(info, 1) == [None, None]


def test_changed_new_map_never_falls_back_to_elapsed_time(tmp_path):
    _, info = session(tmp_path)
    (tmp_path / "archive_spans.json").write_text("{}")
    assert SpeakerReviewAudio(tmp_path).samples(info, 1) == [None, None]


def test_symlink_and_out_of_extent_are_unavailable(tmp_path):
    _, info = session(tmp_path)
    info["sample_events"][0]["end"] = 100
    assert SpeakerReviewAudio(tmp_path).samples(info, 1)[0] is None
    (tmp_path / "audio_sys.wav").rename(tmp_path / "other.wav")
    (tmp_path / "audio_sys.wav").symlink_to(tmp_path / "other.wav")
    assert SpeakerReviewAudio(tmp_path).samples(info, 1) == [None, None]


async def test_native_capture_quote_metadata_selects_exact_archived_pcm(tmp_path):
    from unittest.mock import patch

    from tests.native_pipeline_harness import native_pipeline, wait_for_event
    from tests.test_turn_audio_map import _stt, _SysFeeder, _text_event

    async with native_pipeline(
        sys_audio=True, with_runtime=True, recordings_dir=tmp_path
    ) as owner:
        with patch("scarecrow.transcriber.client.stt_pcm", side_effect=_stt):
            _SysFeeder(owner).burst(10000)
            assert await wait_for_event(owner, _text_event(10000))
            directory = owner.session.session_dir
            owner.stop()
    events = [
        json.loads(line)
        for line in (directory / "transcript.jsonl").read_bytes().splitlines()
        if line.strip()
    ]
    _write_sidecar(
        directory, segments=[{"start": 0, "end": 100, "speaker": "SPEAKER_00"}]
    )
    info = _extract_segment_cluster_samples(directory, 1, events)[1]["SPEAKER_00"]
    reader = SpeakerReviewAudio(directory)
    assert reader.audio_map.available
    sample = reader.samples(info, 1)[0]
    assert sample["kind"] == "quote"
    located = next(turn for turn in reader.audio_map.turns if turn["source"] == "sys")
    expected = np.concatenate(reader.audio_map.read_turn(located["turn_id"]))
    actual = []
    for item in sample["ranges"]:
        with sf.SoundFile(directory / item["file"]) as handle:
            start = round(item["start_s"] * handle.samplerate)
            end = round(item["end_s"] * handle.samplerate)
            handle.seek(start)
            actual.append(handle.read(end - start, dtype="int16", always_2d=True))
    np.testing.assert_array_equal(np.concatenate(actual), expected)
