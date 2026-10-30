"""Roster attribution replay: re-detect speakers on a stopped recording's audio.

The replay gate cuts every located turn's audio out of the archive through
``turn_audio_map``, runs the real ``LiveSpeakerDetector`` over it in a scratch
copy of the session (the recording itself is only read), and scores how well
the replayed clusters reproduce the speakers a human assigned.

Ground truth is the journal folded whole, keeping only lines of human
provenance (assigned, moved by a ``following`` assign, in a speaker a person
named or merged into, or a roster fold's human entries); a line that merely
carries an automatic detection or a source default is not truth.

The embedder is injected (``embedder_factory``) so the gate is testable with
synthetic voices; the CLI ``scripts/roster_replay_gate.py`` uses the real one.
Output is counts only: no names, text, speaker ids or session path.
"""

from __future__ import annotations

import logging
import shutil
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Mapping
from pathlib import Path

import numpy as np

from scarecrow.audio_util import finalize_audio
from scarecrow.live_speaker_labels import (
    append_ops,
    fold,
    read_ops,
)
from scarecrow.recording_document import RecordingDocumentError
from scarecrow.turn_audio_map import (
    TurnAudioMap,
    build_turn_audio_map,
    transcript_turn_pairs,
)

GATE = "participants-mode install gate 3b: roster attribution replay"
STT_RATE = 16000
PURITY_PASS = 0.9
# One voice holding at least this share of the truth lines proves no
# multi-speaker discrimination, whatever the replay did.
DEGENERATE_SHARE = 0.95
# Journal ops that configure the closed-set roster; replayed as given. The
# replay re-derives every ``detect`` and ``bind`` itself.
SETUP_OPS = frozenset({"roster", "participant_metadata"})
LOCATED = ("exact", "partial")


def human_truth(ops, pairs: list[tuple[str, str]]) -> dict[str, str]:
    """Entry id to speaker id for lines of human provenance in the journal.

    The journal is folded whole (detections included, as the live session saw
    it) and only lines a person vouched for are kept: assigned or
    ``following``-moved by an assign, or sitting in a speaker the person named
    or merged into; in roster mode, the fold's own ``human_entries``. Lines
    that merely carry a detection or a source default are not truth. Split
    parts are not whole lines and are left out.
    """
    from scarecrow.live_speaker_changes import canonicalizer, reconciled_ops
    from scarecrow.live_speaker_fold import FoldRun, entry_pairs

    active = reconciled_ops(ops)
    run = FoldRun(active, entry_pairs(pairs), canonicalizer(active))
    for op in active:
        run.apply(op)
    state = run.finish()
    wanted = {entry for entry, _source in pairs}
    if state.roster:
        vouched = set(state.human_entries)
    else:
        named = {sid for sid, info in state.speakers.items() if info.get("human")}
        vouched = (
            {e for e, sid in state.assignments.items() if sid in named}
            | run.human_assigned
            | run.following_protected
        )
    return {
        entry: speaker
        for entry, speaker in state.assignments.items()
        if entry in vouched and entry in wanted
    }


def score_attribution(truth: Mapping[str, str], replay: Mapping[str, str]) -> dict:
    """Cluster purity of ``replay`` against ``truth`` over their common lines."""
    common = [entry for entry in truth if entry in replay]
    table: dict[str, Counter] = {}
    for entry in common:
        table.setdefault(replay[entry], Counter())[truth[entry]] += 1
    agreeing = sum(max(counts.values()) for counts in table.values())
    voices = Counter(truth[entry] for entry in common)
    per_voice = []
    for voice, lines in voices.most_common():
        best = max((counts[voice] for counts in table.values()), default=0)
        per_voice.append({"lines": lines, "in_dominant_cluster": best})
    return {
        "scored_lines": len(common),
        "clusters": len(table),
        "purity": round(agreeing / len(common), 4) if common else None,
        "per_voice": per_voice,
    }


def cut_turn_pcm(
    audio_map: TurnAudioMap, turn: dict, *, apply_gain: bool = False
) -> np.ndarray | None:
    """A turn's located audio as mono float32 at the STT rate, else None.

    When ``apply_gain`` is True, applies callback-captured gain correction exactly
    once before resampling for eligible raw mic audio, leaving AEC support and
    system audio unboosted. When False (the default), returns raw archive PCM.
    """
    gain_entries = None
    if apply_gain and getattr(audio_map, "available", False):
        session_dir = getattr(audio_map, "session_dir", None)
        if session_dir is not None:
            try:
                from scarecrow.capture_gain import load_capture_gain

                gain_entries = load_capture_gain(
                    session_dir, getattr(audio_map, "_registry", None)
                )
            except (OSError, ValueError, TypeError, KeyError):
                logging.getLogger(__name__).warning(
                    "Capture gain unavailable; using raw PCM"
                )
                gain_entries = None

    chunks = []
    for item in turn["ranges"]:
        data = audio_map.read_range(item)
        if apply_gain and gain_entries is not None:
            from scarecrow.capture_gain import apply_capture_gain_to_range

            data = apply_capture_gain_to_range(
                data, item, capture_gain_entries=gain_entries
            )
        mono = data[:, 0] if data.shape[1] == 1 else data.mean(axis=1)
        mono_f = np.asarray(mono, np.float32) / 32768.0
        chunks.append(
            finalize_audio(
                [mono_f],
                item["sample_rate"],
                STT_RATE,
                input_format="float32",
            )
        )
    return np.concatenate(chunks) if chunks else None


def _truth_counts(truth: Mapping[str, str], sources: Mapping[str, str]) -> dict:
    """Counts-only shape of the truth: lines, lines per voice, mic lines."""
    return {
        "human_labeled_lines": len(truth),
        "per_voice_lines": sorted(Counter(truth.values()).values(), reverse=True),
        "mic_lines_with_human_truth": sum(
            1 for entry in truth if sources.get(entry) == "mic"
        ),
    }


def _seed_scratch(session: Path, scratch: Path, ops) -> None:
    """Copy the transcript and journal the roster setup ops, nothing else."""
    shutil.copyfile(session / "transcript.jsonl", scratch / "transcript.jsonl")
    setup = [dict(op) for op in ops if op.get("op") in SETUP_OPS]
    if setup:
        append_ops(scratch, setup)


def _coverage(audio_map: TurnAudioMap, truth: Mapping[str, str]) -> dict:
    by_entry = {t["entry_id"]: t for t in audio_map.turns}
    located = {e for e in truth if by_entry.get(e, {}).get("status") in LOCATED}
    mic_truth = sum(1 for e in truth if by_entry.get(e, {}).get("source") == "mic")
    return {
        "human_labeled_lines": len(truth),
        "with_located_audio": len(located),
        "without_located_audio": len(truth) - len(located),
        "mic_lines_with_human_truth": mic_truth,
        "mic_lines_with_located_audio": sum(
            1 for e in located if by_entry[e]["source"] == "mic"
        ),
    }


def replay_roster(
    session_dir: Path | str,
    *,
    detector_factory: Callable[[int], object],
    scratch_root: Path | str | None = None,
    timeout: float = 600.0,
    progress: Callable[[str], None] | None = None,
    recording_id: str | None = None,
) -> dict:
    """Replay roster attribution on ``session_dir`` and return the gate report.

    Args:
        session_dir: A stopped recording (read only).
        detector_factory: Builds a ``LiveSpeakerDetector`` whose queue holds the
            given number of turns, with the embedder under test.
        scratch_root: Parent of the throwaway work directory (system default).
        timeout: Seconds to wait for the detector to drain.
        progress: Optional sink for one-line progress messages.
        recording_id: Archive recording id when the directory was renamed.

    Returns:
        A counts-only report. ``status`` is ``PASS`` or ``FAIL`` when the truth
        is multi-speaker and located, ``INCONCLUSIVE`` when it is degenerate
        (one voice), and ``BLOCKED`` when audio or truth cannot be established.
    """
    say = progress or (lambda _message: None)
    session = Path(session_dir)
    audio_map = build_turn_audio_map(session, recording_id)
    report: dict = {"gate": GATE, "data_rule": "counts only", "status": "BLOCKED"}
    if not audio_map.available:
        report["reason"] = audio_map.reason
        # Truth needs only the transcript and journal, so an older recording
        # still answers how many lines a person vouched for, per voice.
        pairs = transcript_turn_pairs(session)
        try:
            truth = human_truth(read_ops(session)[0], pairs) if pairs else {}
        except (OSError, ValueError, RecordingDocumentError) as exc:
            report["ground_truth"] = {"unavailable": type(exc).__name__}
            return report
        report["ground_truth"] = {
            "method": "journal fold, human-provenance lines only",
            **_truth_counts(truth, dict(pairs)),
        }
        return report
    pairs = [(t["entry_id"], t["source"]) for t in audio_map.turns]
    ops, _ = read_ops(session)
    truth = human_truth(ops, pairs)
    coverage = _coverage(audio_map, truth)
    report["audio_alignment"] = {
        "summary": audio_map.summary(),
        "journal_complete": audio_map.journal_complete,
    }
    report["ground_truth"] = {
        "method": "journal fold, human-provenance lines only",
        **coverage,
        "per_voice_lines": _truth_counts(truth, dict(pairs))["per_voice_lines"],
    }
    by_entry = {t["entry_id"]: t for t in audio_map.turns}
    candidates = [
        (entry, by_entry[entry])
        for entry, _source in pairs
        if by_entry[entry]["status"] in LOCATED
    ]
    scratch_parent = Path(scratch_root) if scratch_root else None
    work = Path(tempfile.mkdtemp(prefix="roster-replay-", dir=scratch_parent))
    try:
        try:
            _seed_scratch(session, work, ops)
        except (OSError, ValueError, RecordingDocumentError) as exc:
            report["reason"] = "roster_setup_rejected"
            report["detail"] = type(exc).__name__
            return report
        detector = detector_factory(len(candidates) + 8)
        detector.begin(work)
        submitted = 0
        try:
            for index, (entry, turn) in enumerate(candidates, 1):
                pcm = cut_turn_pcm(audio_map, turn)
                if pcm is not None and detector.submit(
                    entry, turn["source"], pcm, STT_RATE
                ):
                    submitted += 1
                if index % 50 == 0:
                    say(f"cut {index}/{len(candidates)} turns")
            deadline = time.monotonic() + timeout
            while detector.busy() and time.monotonic() < deadline:
                time.sleep(0.05)
            drained = not detector.busy()
        finally:
            detector.end()
        replayed_ops, _ = read_ops(work)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    replay = fold(replayed_ops, pairs).assignments
    scored_truth = {e: s for e, s in truth.items() if e in {c[0] for c in candidates}}
    score = score_attribution(scored_truth, replay)
    report["replay"] = {
        "turns_with_located_audio": len(candidates),
        "turns_submitted": submitted,
        "detector_drained": drained,
        "detections": sum(1 for op in replayed_ops if op.get("op") == "detect"),
        **score,
    }
    report["status"] = _status(score, drained, report)
    return report


def _status(score: dict, drained: bool, report: dict) -> str:
    """Verdict from the score; every degenerate or unprovable case is explicit."""
    voices = score["per_voice"]
    total = score["scored_lines"]
    if not drained or not total:
        report["reason"] = "replay_incomplete" if not drained else "no_scorable_lines"
        return "BLOCKED"
    degenerate = len(voices) < 2 or voices[0]["lines"] >= DEGENERATE_SHARE * total
    report["ground_truth"]["degenerate"] = degenerate
    if degenerate:
        report["reason"] = "truth_has_no_multi_speaker_discrimination"
        return "INCONCLUSIVE"
    return "PASS" if score["purity"] >= PURITY_PASS else "FAIL"
