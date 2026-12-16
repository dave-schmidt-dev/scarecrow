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
    from tests.test_recording_audio_seek import _wait_for_sys_archive_acks
    from tests.test_turn_audio_map import _stt, _SysFeeder, _text_event

    async with native_pipeline(
        sys_audio=True, with_runtime=True, recordings_dir=tmp_path
    ) as owner:
        with patch("scarecrow.transcriber.client.stt_pcm", side_effect=_stt):
            _SysFeeder(owner).burst(10000)
            # A loaded host can leave archive chunks unacknowledged, which
            # makes the turn partial and the quote sample absent.
            await _wait_for_sys_archive_acks(owner)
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


def _write_mic_sidecar(session_dir, segments, *, offset=0):
    from scarecrow.session_layout import diarization_path

    sidecar = {
        "version": 1,
        "channel": "mic",
        "segment": 1,
        "model": "test",
        "device": "cpu",
        "num_speakers_hint": None,
        "speaker_names": [],
        "mic_speaker": None,
        "segment_elapsed_offset": offset,
        "wall_time_seconds": 0.0,
        "segments": segments,
    }
    diarization_path(session_dir, "mic", 1).write_text(
        json.dumps(sidecar), encoding="utf-8"
    )


def _spaced_words(start, step, text):
    return [
        [round(start + i * step, 3), round(start + (i + 0.8) * step, 3), word]
        for i, word in enumerate(text.split())
    ]


def test_word_attribution_extracts_minority_speaker_excerpts_inside_chunks(tmp_path):
    sf.write(
        tmp_path / "audio.wav",
        np.linspace(-0.5, 0.5, 90000),
        1000,
        subtype="PCM_16",
    )
    _write_mic_sidecar(
        tmp_path,
        segments=[
            {"start": 0.301, "end": 4.891, "speaker": "SPEAKER_00"},
            {"start": 5.431, "end": 12.502, "speaker": "SPEAKER_00"},
            {"start": 12.502, "end": 15.792, "speaker": "SPEAKER_01"},
            {"start": 19.538, "end": 22.880, "speaker": "SPEAKER_01"},
            {"start": 24.095, "end": 30.035, "speaker": "SPEAKER_00"},
            {"start": 30.400, "end": 58.000, "speaker": "SPEAKER_00"},
            {"start": 58.300, "end": 58.700, "speaker": "SPEAKER_01"},
            {"start": 60.500, "end": 75.500, "speaker": "SPEAKER_00"},
            {"start": 77.400, "end": 88.000, "speaker": "SPEAKER_00"},
        ],
    )
    event0_words = [
        *_spaced_words(0.5, 1.0, "we took a walk"),
        *_spaced_words(5.6, 0.9, "then stopped at the park near home"),
        [12.64, 13.44, "wonderful"],
        [13.44, 13.76, "okay"],
        *_spaced_words(13.8, 0.27, "and did you see her birthday"),
        [15.42, 15.70, "bandana"],
        *_spaced_words(19.9, 0.4, "yeah it was it was really"),
        [22.30, 22.80, "cute"],
        *_spaced_words(24.3, 1.0, "she liked running around outside"),
    ]
    event1_words = [
        *_spaced_words(
            1.6, 0.55, "then we walked back down the trail before dinner started today"
        ),
        [29.4, 29.6, "right"],
    ]
    event2_words = _spaced_words(0.8, 0.65, "afterwards everyone sat on the porch")
    event3_words = _spaced_words(0.8, 0.7, "until sunset")
    events = [
        {
            "type": "transcript",
            "source": "mic",
            "elapsed": elapsed,
            "text": " ".join(w[2] for w in words),
            "words": words,
        }
        for elapsed, words in (
            (0, event0_words),
            (29, event1_words),
            (60, event2_words),
            (77, event3_words),
        )
    ]
    (tmp_path / "transcript.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in events)
    )

    seg_info = _extract_segment_cluster_samples(tmp_path, 1, events)[1]
    sp0 = seg_info["SPEAKER_00"]
    sp1 = seg_info["SPEAKER_01"]

    assert sp1["samples"] == [
        "wonderful okay and did you see her birthday bandana",
        "yeah it was it was really cute",
    ]
    assert len(sp0["samples"]) == 2
    assert (
        sp0["samples"][0]
        == "then we walked back down the trail before dinner started today"
    )
    assert sp0["samples"][1] == "then stopped at the park near home"
    for minority_word in ("wonderful", "bandana", "cute", "right"):
        assert all(minority_word not in sample for sample in sp0["samples"])

    assert sp1["sample_events"][0]["event"] is events[0]
    assert sp1["sample_events"][1]["event"] is events[0]
    assert (sp1["sample_events"][0]["start"], sp1["sample_events"][0]["end"]) == (
        12.502,
        15.792,
    )
    assert (sp1["sample_events"][1]["start"], sp1["sample_events"][1]["end"]) == (
        19.538,
        22.880,
    )
    assert (
        sp1["sample_events"][0]["word_start_s"],
        sp1["sample_events"][0]["word_end_s"],
    ) == (12.64, 15.7)
    assert (
        sp1["sample_events"][1]["word_start_s"],
        sp1["sample_events"][1]["word_end_s"],
    ) == (19.9, 22.8)

    legacy_audio = SpeakerReviewAudio(tmp_path).samples(sp1, 1)
    assert [s["kind"] for s in legacy_audio] == ["excerpt", "excerpt"]
    assert [
        (s["ranges"][0]["start_s"], s["ranges"][0]["end_s"]) for s in legacy_audio
    ] == [
        (12.502, 15.792),
        (19.538, 22.880),
    ]


def test_word_attribution_tolerance_overlap_and_tiebreak(tmp_path):
    _write_sidecar(
        tmp_path,
        segments=[
            {"start": 1.0, "end": 2.0, "speaker": "SPEAKER_00"},
            {"start": 2.0, "end": 4.0, "speaker": "SPEAKER_01"},
            {"start": 4.0, "end": 4.6, "speaker": "SPEAKER_00"},
            {"start": 5.5, "end": 6.5, "speaker": "SPEAKER_00"},
        ],
    )
    events = [
        {
            "type": "transcript",
            "source": "sys",
            "elapsed": 0,
            "text": "early edge tie later overlap",
            "words": [
                [0.2, 0.4, "early"],  # mid 0.30 (> 0.25s from 1.0) -> unattributed
                [0.7, 0.9, "edge"],  # mid 0.80 (within 0.25s of 1.0) -> SPEAKER_00
                [1.9, 2.1, "tie"],  # mid 2.0, equal 0.1s overlap -> SPEAKER_00
                [2.1, 2.3, "later"],  # mid 2.2 -> SPEAKER_01
                [3.7, 4.1, "overlap"],  # mid 3.9, 0.3s in SPEAKER_01 vs 0.1s
            ],
        },
        {
            "type": "transcript",
            "source": "sys",
            "elapsed": 0,
            "text": "before gap after",
            "words": [
                [4.1, 4.4, "before"],
                [4.9, 5.1, "gap"],  # mid 5.0 (> 0.25s from 4.6 and 5.5)
                [5.6, 5.9, "after"],
            ],
        },
    ]
    seg_info = _extract_segment_cluster_samples(tmp_path, 1, events)[1]
    assert seg_info["SPEAKER_00"]["samples"] == ["edge tie", "before"]
    assert seg_info["SPEAKER_01"]["samples"] == ["later overlap"]


def test_events_without_words_still_use_start_point_fallback(tmp_path):
    _write_sidecar(
        tmp_path,
        segments=[
            {"start": 1.0, "end": 3.0, "speaker": "SPEAKER_00"},
            {"start": 4.0, "end": 7.0, "speaker": "SPEAKER_01"},
        ],
        offset=10,
    )
    events = [
        {
            "type": "transcript",
            "source": "sys",
            "elapsed": 12,
            "text": "no words payload here",
        },
        {
            "type": "transcript",
            "source": "sys",
            "elapsed": 15,
            "text": "empty words falls back",
            "words": [],
        },
    ]
    seg_info = _extract_segment_cluster_samples(tmp_path, 1, events)[1]
    assert seg_info["SPEAKER_00"]["samples"] == ["no words payload here"]
    assert seg_info["SPEAKER_01"]["samples"] == ["empty words falls back"]
    assert "word_start_s" not in seg_info["SPEAKER_00"]["sample_events"][0]
    assert "word_end_s" not in seg_info["SPEAKER_00"]["sample_events"][0]
    assert "word_start_s" not in seg_info["SPEAKER_01"]["sample_events"][0]


def test_exact_map_word_subrange_and_duration_refusal(tmp_path, monkeypatch):
    sf.write(
        tmp_path / "audio_mic.wav",
        np.linspace(-0.5, 0.5, 40000),
        1000,
        subtype="PCM_16",
    )
    _write_mic_sidecar(
        tmp_path,
        segments=[
            {"start": 0.5, "end": 5.0, "speaker": "SPEAKER_00"},
            {"start": 6.0, "end": 10.0, "speaker": "SPEAKER_01"},
            {"start": 11.0, "end": 15.0, "speaker": "SPEAKER_01"},
        ],
    )
    words = [
        [1.0, 2.0, "host"],
        [2.0, 3.0, "intro"],
        [6.2, 7.0, "first"],
        [7.1, 8.2, "guest"],
        [8.3, 9.5, "excerpt"],
        [11.4, 12.0, "second"],
        [12.1, 13.6, "quote"],
    ]
    events = [
        {
            "type": "transcript",
            "source": "mic",
            "elapsed": 0,
            "text": " ".join(w[2] for w in words),
            "words": words,
            "timestamp": "2026-01-01T00:00:00Z",
        }
    ]
    (tmp_path / "transcript.jsonl").write_text(json.dumps(events[0]) + "\n")

    sp1_info = _extract_segment_cluster_samples(tmp_path, 1, events)[1]["SPEAKER_01"]
    reader = SpeakerReviewAudio(tmp_path)
    turn_ranges = [
        {
            "audio_asset_id": "audio_mic",
            "sample_rate": 1000,
            "start_frame": 10000,  # origin = 10.0s, duration = 20.0s
            "end_frame": 30000,
        }
    ]
    reader.audio_map = SimpleNamespace(
        available=True,
        _registry={},
        turn=lambda key: (
            {
                "source": "mic",
                "status": "exact",
                "ranges": turn_ranges,
            }
            if key == "line-0"
            else None
        ),
    )
    monkeypatch.setattr(
        "scarecrow.session.archive_spans.resolve_archive_asset",
        lambda *_: tmp_path / "audio_mic.wav",
    )

    samples = reader.samples(sp1_info, 1)
    assert [s["kind"] for s in samples] == ["quote", "quote"]
    assert [(s["ranges"][0]["start_s"], s["ranges"][0]["end_s"]) for s in samples] == [
        (16.2, 19.5),
        (21.4, 23.6),
    ]
    audio, rate = sf.read(tmp_path / "audio_mic.wav")
    assert np.mean(audio[int(21.4 * rate) : int(23.6 * rate)]) > np.mean(
        audio[int(16.2 * rate) : int(19.5 * rate)]
    )

    # word_end_s exceeding the single turn range's duration (here 12.0s) is refused.
    turn_ranges[0]["end_frame"] = 22000
    refused = reader.samples(sp1_info, 1)
    assert refused[0]["ranges"][0]["start_s"] == 16.2
    assert refused[1] is None

    # A word excerpt in a multi-range turn is refused rather than playing the
    # whole turn as if it were the quoted words.
    turn_ranges.append(
        {
            "audio_asset_id": "audio_mic",
            "sample_rate": 1000,
            "start_frame": 25000,
            "end_frame": 27000,
        }
    )
    assert reader.samples(sp1_info, 1) == [None, None]
