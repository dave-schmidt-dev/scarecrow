"""Hermetic tests for scripts/analyze_capture_quality.py.

A synthetic session with known inversions, short mic lines and detection
coverage, plus synthetic bridge logs. The fixture words are distinctive so the
printed output can be checked for leaked transcript text.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from analyze_capture_quality import (  # noqa: E402
    analyze,
    main,
    read_session,
    read_speakers,
)

from scarecrow.batch_jobs.live_sink import NO_PCM_LOG  # noqa: E402
from scarecrow.live_speaker_detection import LOST_WORK_LOG  # noqa: E402
from scarecrow.live_speaker_labels import JOURNAL_FILENAME, read_ops  # noqa: E402
from scarecrow.recording_document_io import parse_source_entries  # noqa: E402

WORDS = [
    *("quokka", "zeppelin", "marmalade", "orbit", "lantern", "pivot", "narwhal"),
    *("sequence", "beacon", "tundra", "falcon", "velvet", "cascade", "saffron"),
    *("glacier", "harbor", "juniper", "pelican", "memo", "cobalt", "meadow"),
    *("ripple", "thunder", "orchid", "compass", "wander"),
]


def _line(source: str, elapsed: float, text: str) -> dict:
    return {
        "type": "transcript",
        "source": source,
        "elapsed": elapsed,
        "timestamp": "2026-10-12T09:00:10",
        "text": text,
    }


EVENTS = [
    {"type": "session_start", "schema_version": 1, "timestamp": "2026-10-12T09:00:00"},
    _line("mic", 1.0, "Quokka zeppelin."),  # line_1: short mic line
    _line("mic", 5.0, "Marmalade orbit lantern pivot."),  # line_2
    _line("mic", 3.0, "Narwhal sequence beacon."),  # line_3: same-source inversion
    _line("sys", 6.0, "Tundra falcon velvet cascade."),  # line_4: no detect op
    _line("sys", 8.0, "Saffron glacier harbor."),  # line_5: split, both subs detected
    _line("mic", 7.0, "Juniper okay."),  # line_6: short; cross-source backstep 1 s
    {
        "type": "note",
        "tag": "NOTE",
        "text": "Pelican memo.",
        "annotation_id": "n1",
        "source": "native",
        "timestamp": "2026-10-12T09:00:20",
    },
    _line("sys", 9.0, "Cobalt meadow ripple thunder."),  # line_8: split, one sub
    _line("mic", 10.0, "Orchid compass wander."),  # line_9
    {"type": "session_end", "timestamp": "2026-10-12T09:00:30"},
]


def _op(index: int, op: str, entry_id: str) -> dict:
    return {"op": op, "op_id": f"op-{index}", "ts": float(index), "entry_id": entry_id}


OPS = [
    {**_op(1, "detect", "line_1"), "speaker_id": "ls:1", "confidence": 0.9},
    {**_op(2, "detect", "line_2"), "speaker_id": "ls:1", "confidence": 0.9},
    {**_op(3, "detect", "line_3"), "speaker_id": "ls:1", "confidence": 0.9},
    {**_op(4, "split", "line_5"), "at_words": [2]},
    {**_op(5, "detect", "line_5~1"), "speaker_id": "ls:2", "confidence": 0.9},
    {**_op(6, "detect", "line_5~2"), "speaker_id": "ls:2", "confidence": 0.9},
    {**_op(7, "assign", "line_6"), "speaker_id": "ls:1", "scope": "turn"},
    {**_op(8, "split", "line_8"), "at_words": [2]},
    {**_op(9, "detect", "line_8~1"), "speaker_id": "ls:2", "confidence": 0.9},
    {**_op(10, "detect", "line_9"), "speaker_id": "ls:1", "confidence": 0.9},
]

SLOW = (
    "scarecrow.batch_jobs.core WARNING Slow capture buffering before STT submit: "
    "source={source} window_elapsed=3 live_elapsed=5 capture_to_submit={cts}s "
    "audio_seconds=0.500{extra}"
)
NEW_FIELDS = " poll_to_submit=0.020 poll_gap={gap} held_s=1.170 prev_drain_kind={kind}"
SESSION_LOG = [
    "2026-10-12 08:59:50,000 scarecrow.native_bridge INFO bridge ready",
    "2026-10-12 09:00:02,000 scarecrow.batch_policy DEBUG mic_vad_drain source=mic "
    "window_elapsed=0.000 window_s=1.000 gate=submitted_primary",
    "2026-10-12 09:00:05,100 "
    + SLOW.format(
        source="mic",
        cts="1.520",
        extra=NEW_FIELDS.format(gap="0.150", kind="low_speech"),
    ),
    "2026-10-12 09:00:06,000 scarecrow.transcriber WARNING Slow STT inference: "
    "duration=2.100s audio_seconds=4.000",
    "2026-10-12 09:00:09,000 scarecrow.batch_policy DEBUG mic_vad_drain source=mic "
    "window_elapsed=5.000 window_s=1.250 gate=suppressed",
    "2026-10-12 09:00:12,000 " + SLOW.format(source="sys", cts="1.100", extra=""),
    "Traceback (most recent call last):",
    "2026-10-12 09:00:20,000 scarecrow.live_summary_lifecycle WARNING Live summary "
    "child dropped: reason=exchange_failed request=summary error=TimeoutError "
    "recent_drops=1 respawn=allowed",
    "2026-10-12 09:00:21,500 "
    + SLOW.format(
        source="mic", cts="2.400", extra=NEW_FIELDS.format(gap="nan", kind="submit")
    ),
    "2026-10-12 09:00:25,000 scarecrow.batch_policy DEBUG mic_vad_drain source=mic "
    "window_elapsed=9.000 window_s=0.800 gate=submitted_primary",
]
NEXT_SESSION_LOG = [
    "2026-10-12 09:01:05,000 "
    + SLOW.format(
        source="sys", cts="3.000", extra=NEW_FIELDS.format(gap="0.200", kind="submit")
    ),
    "2026-10-12 09:01:06,000 scarecrow.batch_policy DEBUG mic_vad_drain source=mic "
    "window_elapsed=1.000 window_s=1.000 gate=suppressed",
]


def _session(tmp_path: Path) -> Path:
    directory = tmp_path / "session"
    directory.mkdir()
    lines = [json.dumps(event) for event in EVENTS]
    (directory / "transcript.jsonl").write_text("\n".join(lines) + "\n")
    with open(directory / JOURNAL_FILENAME, "w", encoding="utf-8") as handle:
        for op in OPS:
            handle.write(json.dumps(op) + "\n")
    return directory


def _log(tmp_path: Path, name: str, lines: list[str]) -> Path:
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_entry_ids_match_the_production_source_parse(tmp_path):
    directory = _session(tmp_path)
    _, source_entries = parse_source_entries(
        (directory / "transcript.jsonl").read_bytes()
    )
    produced = [e.entry_id for e in source_entries if e.entry_type == "transcript"]
    assert [entry.entry_id for entry in read_session(directory).entries] == produced
    assert len(read_ops(directory)[0]) == len(OPS)  # every fixture op is valid


def test_transcript_counts_are_exact(tmp_path):
    counts = analyze(_session(tmp_path))

    assert counts["entries"] == {"mic": 5, "sys": 3}
    assert counts["same_source_inversions"] == 1
    assert counts["cross_source_inversions"] == 1
    assert counts["cross_source_max_backstep_s"] == 1.0
    assert counts["short_mic_lines"] == 2
    # line_4 alone lacks a detect or assign op; line_5's sub-entry detects
    # count toward it, and line_8 (one of two sub-entries) is partial.
    assert counts["missing_last_per_source"] == 0
    assert counts["missing_rest"] == 1
    assert counts["split_partial"] == 1
    assert counts["same_source_pairs"] == 3
    assert counts["id_vs_none_pairs"] == 1  # line_4 (none) beside line_5 (ls:2)
    assert counts["run_lengths"] == {1: 5, 3: 1}
    assert counts["lines_per_minute"] == {"mic": 10.0, "sys": 6.0}
    assert counts["log_coverage"] == "no_logs"


def test_one_of_two_sub_entries_detected_is_partial_not_covered(tmp_path):
    directory = _session(tmp_path)
    entries = read_session(directory).entries
    _, coverage = read_speakers(directory, entries)
    assert coverage["line_8"] == "partial"
    assert coverage["line_5"] == "covered"  # detects only on its sub-entry ids
    assert coverage["line_4"] == "missing"

    with open(directory / JOURNAL_FILENAME, "a", encoding="utf-8") as handle:
        detect = {**_op(11, "detect", "line_8~2"), "speaker_id": "ls:2"}
        handle.write(json.dumps({**detect, "confidence": 0.9}) + "\n")

    _, coverage = read_speakers(directory, entries)
    assert coverage["line_8"] == "covered"
    assert analyze(directory)["split_partial"] == 0


def test_log_counts_come_from_the_selected_session_only(tmp_path):
    directory = _session(tmp_path)
    log = _log(tmp_path, "bridge.log", SESSION_LOG + NEXT_SESSION_LOG)

    counts = analyze(directory, [log])

    assert counts["log_coverage"] == "complete"
    assert counts["slow_capture"] == 3
    assert counts["slow_capture_by_source"] == {"mic": 2, "sys": 1}
    assert counts["slow_capture_prev_drain_kind"] == {
        "low_speech": 1,
        "submit": 1,
        "unrecorded": 1,
    }
    assert counts["slow_capture_timings"]["capture_to_submit"] == (3, 1.52, 2.4)
    assert counts["slow_capture_timings"]["poll_gap"] == (1, 0.15, 0.15)
    assert counts["mic_vad_drain_gates"] == {"submitted_primary": 2, "suppressed": 1}
    assert counts["near_stall"] == {"either": 2, "slow_stt": 1, "child_drop": 1}
    assert counts["detect_lost"]["lines"] == 0


def _teardown(stamp: str, lost: tuple[int, int, int], no_pcm: int) -> list[str]:
    """The two lines Stop logs while it joins detection, in production wording."""
    return [
        f"{stamp} scarecrow.batch_jobs.live_sink WARNING {NO_PCM_LOG % no_pcm}",
        f"{stamp} scarecrow.live_speaker_detection WARNING {LOST_WORK_LOG % lost}",
    ]


def test_detection_loss_logged_at_stop_counts_for_its_session(tmp_path, capsys):
    directory = _session(tmp_path)
    log = _log(
        tmp_path,
        "bridge.log",
        SESSION_LOG
        + _teardown("2026-10-12 09:00:33,200", (3, 1, 2), 2)  # after session_end
        + _teardown("2026-10-12 09:00:37,000", (5, 5, 5), 5)  # past the grace
        + NEXT_SESSION_LOG
        + _teardown("2026-10-12 09:01:08,000", (7, 7, 7), 7),
    )

    counts = analyze(directory, [log])

    assert counts["detect_lost"] == {
        "queued": 3,
        "invalidated": 1,
        "lost_segments": 2,
        "no_pcm": 2,
        "lines": 2,
    }
    assert main([str(directory), "--log", str(log)]) == 0
    assert (
        "detect_lost_at_stop: queued=3 invalidated=1 lost_segments=2 no_pcm=2 lines=2"
        in capsys.readouterr().out
    )


def test_rotated_pair_reads_like_one_unrotated_file(tmp_path, capsys):
    directory = _session(tmp_path)
    whole = SESSION_LOG + NEXT_SESSION_LOG
    single = _log(tmp_path, "bridge.log", whole)
    rotated = tmp_path / "rotated"
    rotated.mkdir()
    older = _log(rotated, "bridge.log.1", whole[:5])
    newer = _log(rotated, "bridge.log", whole[5:])

    outputs = []
    for logs in ([single], [older, newer], [newer, older]):
        assert (
            main([str(directory), *(arg for p in logs for arg in ("--log", str(p)))])
            == 0
        )
        outputs.append(capsys.readouterr().out)

    assert outputs[0] == outputs[1] == outputs[2]
    assert "slow_capture_warnings: total=3 mic=2 sys=1" in outputs[0]


def test_log_starting_after_the_session_start_is_incomplete(tmp_path, capsys):
    directory = _session(tmp_path)
    late = _log(tmp_path, "bridge.log", SESSION_LOG[5:])

    assert main([str(directory), "--log", str(late)]) == 0

    assert "log_coverage: incomplete" in capsys.readouterr().out


def test_printed_output_carries_no_transcript_text_or_path(tmp_path, capsys):
    directory = _session(tmp_path)
    log = _log(tmp_path, "bridge.log", SESSION_LOG)

    assert main([str(directory), "--log", str(log)]) == 0

    output = capsys.readouterr().out
    lowered = output.lower()
    assert "same_source_inversions: 1" in output
    assert not [word for word in WORDS if word in lowered]
    assert str(tmp_path) not in output and "ls:" not in output
