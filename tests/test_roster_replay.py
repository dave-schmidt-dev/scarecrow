"""Roster replay gate on synthetic voices and a really recorded synthetic session."""

from __future__ import annotations

import json
import shutil
from unittest.mock import patch

from scarecrow.live_speaker_detection import LiveSpeakerDetector
from scarecrow.live_speaker_labels import append_ops
from scarecrow.roster_replay import (
    _status,
    human_truth,
    replay_roster,
    score_attribution,
)
from scarecrow.turn_audio_map import build_turn_audio_map
from tests.native_pipeline_harness import native_pipeline, wait_for_event
from tests.test_live_speaker_detection import MarkerEmbedder, unit
from tests.test_turn_audio_map import _stt, _SysFeeder, _text_event


class _Constant:
    """An embedder that cannot tell voices apart."""

    def embed(self, pcm, sample_rate):
        return unit(0)

    def close(self):
        pass


def _detector(embedder):
    def make(queue_size: int) -> LiveSpeakerDetector:
        return LiveSpeakerDetector(
            embedder_factory=lambda: embedder,
            library_loader=lambda: None,
            queue_size=queue_size,
            stop_timeout=5.0,
        )

    return make


def test_score_is_cluster_purity_over_the_common_lines() -> None:
    truth = {"a": "x", "b": "x", "c": "y", "d": "y", "e": "y"}
    perfect = score_attribution(
        truth, {"a": "1", "b": "1", "c": "2", "d": "2", "e": "2"}
    )
    assert perfect["purity"] == 1.0 and perfect["clusters"] == 2
    merged = score_attribution(truth, dict.fromkeys(truth, "1"))
    assert merged["purity"] == 0.6 and merged["clusters"] == 1
    assert [v["lines"] for v in merged["per_voice"]] == [3, 2]
    assert [v["in_dominant_cluster"] for v in merged["per_voice"]] == [3, 2]
    partial = score_attribution(truth, {"a": "1", "z": "9"})  # only 'a' is common
    assert partial["scored_lines"] == 1
    assert score_attribution({}, {})["purity"] is None


def _detects(assignments: dict[str, str]) -> list[dict]:
    return [
        {"op": "detect", "entry_id": e, "speaker_id": s, "confidence": 0.9}
        for e, s in assignments.items()
    ]


SIX = [(f"line_{i}", "sys") for i in range(6)]


def test_detections_and_defaults_alone_are_not_human_truth() -> None:
    ops = _detects({f"line_{i}": "ls:1" if i < 3 else "ls:2" for i in range(6)})
    assert human_truth(ops, SIX) == {}


def test_a_following_assign_vouches_only_for_lines_it_moved() -> None:
    # Detections first, then a human "following" correction of line_0, then
    # more detected lines: the later lines must not become truth (the 666-of-667
    # shape comes from counting every line that merely sits on a default).
    ops = [
        *_detects({"line_0": "ls:1", "line_1": "ls:1", "line_2": "ls:2"}),
        {
            "op": "assign",
            "entry_id": "line_0",
            "speaker_id": "ls:2",
            "scope": "following",
        },
        *_detects({"line_3": "ls:2", "line_4": "ls:1", "line_5": "ls:2"}),
    ]
    truth = human_truth(ops, SIX)
    assert set(truth) == {"line_0", "line_1"}  # line_1 sat on the corrected speaker
    assert truth["line_0"] == truth["line_1"]


def test_naming_a_speaker_vouches_for_its_lines_and_a_turn_assign_for_one() -> None:
    ops = [
        *_detects({f"line_{i}": "ls:1" if i < 3 else "ls:2" for i in range(6)}),
        {"op": "label", "speaker_id": "ls:2", "name": "Bob"},
        {"op": "assign", "entry_id": "line_0", "speaker_id": "ls:2", "scope": "turn"},
    ]
    truth = human_truth(ops, SIX)
    assert set(truth) == {"line_0", "line_3", "line_4", "line_5"}
    assert set(truth.values()) == {"ls:2"}


def test_status_names_every_degenerate_or_unprovable_case() -> None:
    def verdict(per_voice, purity, drained=True, scored=None):
        score = {
            "scored_lines": sum(v["lines"] for v in per_voice)
            if scored is None
            else scored,
            "per_voice": per_voice,
            "purity": purity,
        }
        report = {"ground_truth": {}}
        return _status(score, drained, report), report.get("reason")

    two = [{"lines": 5}, {"lines": 5}]
    assert verdict(two, 0.95) == ("PASS", None)
    assert verdict(two, 0.6) == ("FAIL", None)
    one_dominant = [{"lines": 666}, {"lines": 1}]  # the 2026-10-12 evidence shape
    assert verdict(one_dominant, 1.0) == (
        "INCONCLUSIVE",
        "truth_has_no_multi_speaker_discrimination",
    )
    assert verdict(two, 1.0, drained=False) == ("BLOCKED", "replay_incomplete")
    assert verdict([], None, scored=0) == ("BLOCKED", "no_scorable_lines")


def test_unavailable_recording_blocks_instead_of_guessing(tmp_path) -> None:
    (tmp_path / "transcript.jsonl").write_text(
        json.dumps({"type": "transcript", "source": "sys", "elapsed": 3, "text": "x"})
        + "\n"
    )
    report = replay_roster(tmp_path, detector_factory=_detector(_Constant()))
    assert report["status"] == "BLOCKED"
    assert report["reason"] == "archive_spans_unavailable"
    assert "audio_alignment" not in report
    assert report["ground_truth"]["human_labeled_lines"] == 0


def test_unlocatable_recording_still_reports_its_truth_shape(tmp_path) -> None:
    """An archive-less recording (the 2026-10-12 kind) still counts its truth."""
    lines = [
        {"type": "transcript", "source": "mic" if i == 5 else "sys", "text": "x"}
        for i in range(6)
    ]
    (tmp_path / "transcript.jsonl").write_text(
        "".join(json.dumps(line) + "\n" for line in lines)
    )
    append_ops(
        tmp_path,
        [
            *_detects({f"line_{i}": "ls:1" if i < 4 else "ls:2" for i in range(6)}),
            {"op": "label", "speaker_id": "ls:1", "name": "Remote"},
            {
                "op": "assign",
                "entry_id": "line_5",
                "speaker_id": "ls:2",
                "scope": "turn",
            },
        ],
    )
    report = replay_roster(tmp_path, detector_factory=_detector(_Constant()))
    assert (report["status"], report["reason"]) == (
        "BLOCKED",
        "archive_spans_unavailable",
    )
    assert report["ground_truth"] == {
        "method": "journal fold, human-provenance lines only",
        "human_labeled_lines": 5,
        "per_voice_lines": [4, 1],
        "mic_lines_with_human_truth": 1,
    }
    assert "Remote" not in json.dumps(report)


async def test_replay_scores_a_real_recording_without_touching_it(
    tmp_path, monkeypatch
) -> None:
    # The test writes every speaker op itself. A live detector that finishes
    # before Stop would journal its own ls:1 detections into the recording,
    # and the roster below would then reuse ids that are no longer fresh.
    monkeypatch.setenv("SCARECROW_LIVE_SPEAKER_DETECTION", "0")
    async with native_pipeline(
        sys_audio=True, with_runtime=True, recordings_dir=tmp_path
    ) as owner:
        with patch("scarecrow.transcriber.client.stt_pcm", side_effect=_stt):
            feeder = _SysFeeder(owner)
            for amplitude, sign in ((10000, 1), (11000, -1), (12000, 1), (13000, -1)):
                feeder.burst(
                    amplitude, sign, loud_chunks=20
                )  # roster mode wants 1.5 s+
                assert await wait_for_event(owner, _text_event(amplitude))
            session = owner.session.session_dir
            owner.stop()

    turns = build_turn_audio_map(session).turns
    entries = [t["entry_id"] for t in turns if t["source"] == "sys"]
    assert len(entries) == 4
    voices = ["ls:1", "ls:2", "ls:1", "ls:2"]
    roster_copy = tmp_path / "roster-copy"
    shutil.copytree(session, roster_copy)

    # Open set: the live detector made two speakers; the human assigned each turn.
    append_ops(
        session,
        [
            *_detects({entries[0]: "ls:1", entries[1]: "ls:2"}),
            *(
                {"op": "assign", "entry_id": e, "speaker_id": v, "scope": "turn"}
                for e, v in zip(entries, voices, strict=True)
            ),
        ],
    )
    before = {p.name: p.read_bytes() for p in session.iterdir() if p.is_file()}

    good = replay_roster(session, detector_factory=_detector(MarkerEmbedder()))
    assert good["ground_truth"]["human_labeled_lines"] == 4
    assert good["ground_truth"]["with_located_audio"] == 4
    assert good["replay"]["turns_submitted"] == 4
    assert good["replay"]["purity"] == 1.0 and good["replay"]["clusters"] == 2
    assert good["status"] == "PASS"

    blind = replay_roster(session, detector_factory=_detector(_Constant()))
    assert blind["replay"]["clusters"] == 1 and blind["replay"]["purity"] == 0.5
    assert blind["status"] == "FAIL"

    after = {p.name: p.read_bytes() for p in session.iterdir() if p.is_file()}
    assert before == after  # the recording itself is never written
    text = json.dumps(good)
    assert "ls:" not in text and str(session) not in text

    # Closed set (participants mode): a roster op, then human member assigns.
    members = [
        {"id": "ls:1", "name": "Ann", "home": "sys"},
        {"id": "ls:2", "name": "Bob", "home": "sys"},
    ]
    append_ops(
        roster_copy,
        [
            {"op": "roster", "members": members},
            *(
                {"op": "assign", "entry_id": e, "speaker_id": v, "scope": "turn"}
                for e, v in zip(entries, voices, strict=True)
            ),
        ],
    )
    closed = replay_roster(
        roster_copy,
        detector_factory=_detector(MarkerEmbedder()),
        recording_id=session.name,
    )
    assert closed["status"] == "PASS", closed
    assert closed["replay"]["turns_submitted"] == 4
    assert closed["replay"]["clusters"] == 2 and closed["replay"]["purity"] == 1.0
    assert "Ann" not in json.dumps(closed)

    # A roster the scratch journal rejects blocks with a reason instead of crashing.
    (roster_copy / "speaker_ops.jsonl").write_text(
        json.dumps({"op": "roster", "members": members, "op_id": "x", "ts": 1.0})
        + "\n"
        + json.dumps({"op": "roster", "members": members, "op_id": "y", "ts": 2.0})
        + "\n"
    )
    rejected = replay_roster(
        roster_copy,
        detector_factory=_detector(MarkerEmbedder()),
        recording_id=session.name,
    )
    assert rejected["status"] == "BLOCKED"
    assert rejected["reason"] == "roster_setup_rejected"
