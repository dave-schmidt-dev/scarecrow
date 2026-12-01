"""Mic saved preferences stay separate from Participants and identity evidence."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from types import SimpleNamespace

import numpy as np
import pytest

from scarecrow.capture_executor.monitoring import MonitoringMixin
from scarecrow.live_speaker_detection import (
    LiveSpeakerDetector,
    _uses_roster_mode,
)
from scarecrow.live_speaker_labels import append_op, fold, read_ops, validate_op
from scarecrow.mic_speaker_defaults import (
    normalize_mic_speaker_defaults,
    read_session_mic_speaker_default_identity,
    read_session_mic_speaker_defaults,
)
from scarecrow.runtime_protocol import CommandName, RuntimeCommand
from scarecrow.session import Session
from scarecrow.speaker_library.primitives import EMBEDDING_MODEL_ID

RATE = 16_000
SYS_MEMBER = {"id": "ls:2", "name": "System speaker", "home": "sys"}


def test_normalize_defaults_bounds_names_and_deduplicates() -> None:
    assert normalize_mic_speaker_defaults([" Alice ", "alice", "Bob  Lee"]) == [
        "Alice",
        "Bob Lee",
    ]
    with pytest.raises(ValueError):
        normalize_mic_speaker_defaults("Alice")
    with pytest.raises(ValueError):
        normalize_mic_speaker_defaults([" "])
    with pytest.raises(ValueError):
        normalize_mic_speaker_defaults(["x" * 81])
    with pytest.raises(ValueError):
        normalize_mic_speaker_defaults(["bad\u0001name"])
    with pytest.raises(ValueError):
        normalize_mic_speaker_defaults(["\ufdfa" * 5])
    with pytest.raises(ValueError):
        normalize_mic_speaker_defaults([f"Person {i}" for i in range(13)])
    with pytest.raises(ValueError):
        validate_op(
            {
                "op": "detect",
                "entry_id": "entry",
                "speaker_id": "ls:1",
                "confidence": 0.5,
                "open_source": "true",
            }
        )


def test_start_validates_defaults_before_session_factory() -> None:
    command = RuntimeCommand(
        CommandName.START, "start", {"mic_speaker_defaults": ["Alice"]}
    )
    assert command.payload["mic_speaker_defaults"] == ["Alice"]
    with pytest.raises(ValueError):
        RuntimeCommand(CommandName.START, "bad", {"mic_speaker_defaults": [None]})
    with pytest.raises(ValueError):
        RuntimeCommand(
            CommandName.START, "bad-control", {"mic_speaker_defaults": ["bad\u0001"]}
        )

    calls = []
    owner = SimpleNamespace(
        _default_cfg=lambda: "cfg",
        _session_factory=lambda **kwargs: calls.append(kwargs) or kwargs,
    )
    MonitoringMixin._make_session(owner, {})
    MonitoringMixin._make_session(owner, {"mic_speaker_defaults": []})
    assert all("mic_speaker_defaults" not in call for call in calls)
    result = MonitoringMixin._make_session(
        owner, {"mic_speaker_defaults": [" Alice ", "alice"]}
    )
    assert result["mic_speaker_defaults"] == ["Alice"]


def test_session_persists_only_nonempty_start_defaults(tmp_path) -> None:
    session = Session(
        base_dir=tmp_path, name="with-default", mic_speaker_defaults=[" Alice "]
    )
    first_line = session.transcript_path.read_text(encoding="utf-8").splitlines()[0]
    event = json.loads(first_line)
    assert event["mic_speaker_defaults"] == ["Alice"]
    session.finalize()

    empty = Session(base_dir=tmp_path, name="without-default")
    first_line = empty.transcript_path.read_text(encoding="utf-8").splitlines()[0]
    event = json.loads(first_line)
    assert "mic_speaker_defaults" not in event
    empty.finalize()

    with pytest.raises(ValueError):
        Session(base_dir=tmp_path, name="invalid", mic_speaker_defaults=["\n"])
    assert not (tmp_path / "invalid").exists()


def test_detector_reads_only_bounded_first_session_start_row(tmp_path) -> None:
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        json.dumps({"type": "session_start", "mic_speaker_defaults": ["Alice"]})
        + "\n"
        + json.dumps({"type": "note", "mic_speaker_defaults": ["Later"]})
        + "\n",
        encoding="utf-8",
    )
    assert read_session_mic_speaker_defaults(tmp_path) == ("Alice",)
    assert read_session_mic_speaker_default_identity(tmp_path) is None

    transcript.write_text(
        json.dumps(
            {
                "type": "session_start",
                "mic_speaker_defaults": ["Alice"],
                "mic_speaker_default_identity": "Dave",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert read_session_mic_speaker_defaults(tmp_path) == ("Alice",)
    assert read_session_mic_speaker_default_identity(tmp_path) == "Dave"

    transcript.write_text(
        json.dumps({"type": "session_start"}) + "\n", encoding="utf-8"
    )
    assert read_session_mic_speaker_defaults(tmp_path) == ()
    assert read_session_mic_speaker_default_identity(tmp_path) is None

    transcript.write_text(
        json.dumps({"type": "session_start", "mic_speaker_default_identity": "\u0001"})
        + "\n",
        encoding="utf-8",
    )
    assert read_session_mic_speaker_default_identity(tmp_path) is None


def test_detector_start_read_rejects_oversize_symlink_and_fifo(tmp_path) -> None:
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_bytes(b"x" * 16_385 + b"\n")
    assert read_session_mic_speaker_defaults(tmp_path) == ()
    assert read_session_mic_speaker_default_identity(tmp_path) is None

    real = tmp_path / "real.jsonl"
    real.write_text(
        json.dumps({"type": "session_start", "mic_speaker_defaults": ["Alice"]}) + "\n",
        encoding="utf-8",
    )
    transcript.unlink()
    transcript.symlink_to(real)
    assert read_session_mic_speaker_defaults(tmp_path) == ()
    assert read_session_mic_speaker_default_identity(tmp_path) is None

    transcript.unlink()
    os.mkfifo(transcript)
    assert read_session_mic_speaker_defaults(tmp_path) == ()
    assert read_session_mic_speaker_default_identity(tmp_path) is None


@dataclass
class Match:
    name: str
    score: float
    tier: str


class FakeLibrary:
    available = True
    embedding_model = EMBEDDING_MODEL_ID

    def __init__(self, matches, *, available=True):
        self.matches = matches
        self.available = available

    def model_matches(self):
        return self.available

    def match(self, _vector):
        return self.matches


def _library_name(
    tmp_path,
    matches,
    defaults,
    *,
    source="mic",
    speaker_id=None,
    library_available=True,
    established=True,
):
    session = Session(
        base_dir=tmp_path,
        name=f"session-{time.monotonic_ns()}",
        mic_speaker_defaults=defaults,
    )
    detector = LiveSpeakerDetector(
        library_loader=lambda: FakeLibrary(matches, available=library_available)
    )
    detector.begin(session.session_dir)
    try:
        return detector._library_name(
            detector._session,
            SimpleNamespace(centroid=np.ones(4), speaker_id=speaker_id),
            source,
            established=established,
        )
    finally:
        detector.end()
        session.finalize()


def test_saved_default_breaks_only_a_high_tier_score_tie(tmp_path) -> None:
    tied = [Match("Alice", 0.9000004, "high"), Match("Bob", 0.9, "high")]
    assert _library_name(tmp_path, tied, ["Bob"]) == "Bob"
    assert _library_name(tmp_path, tied, ["Bob"], source="sys") == "Alice"
    assert (
        _library_name(tmp_path, tied, ["Bob"], speaker_id="human-picked-speaker")
        == "Alice"
    )

    stronger = [Match("Alice", 0.90001, "high"), Match("Bob", 0.9, "high")]
    assert _library_name(tmp_path, stronger, ["Bob"]) == "Alice"
    low_profile = [Match("Alice", 0.9, "high"), Match("Bob", 0.89, "low")]
    assert _library_name(tmp_path, low_profile, ["Bob"]) == "Alice"


def test_missing_or_ambiguous_profile_cannot_claim_default(tmp_path) -> None:
    missing = [Match("Alice", 0.9, "high")]
    assert _library_name(tmp_path, missing, ["Unprofiled"]) == "Alice"
    ambiguous = [
        Match("Alice", 0.9, "high"),
        Match("Bob", 0.9, "high"),
        Match(" bob ", 0.9, "high"),
    ]
    assert _library_name(tmp_path, ambiguous, ["Bob"]) == "Alice"
    assert (
        _library_name(
            tmp_path, [Match("Bob", 0.9, "high")], ["Bob"], library_available=False
        )
        is None
    )


def test_clearly_leading_possible_match_names_an_established_voice(tmp_path):
    leading = [Match("Rey", 0.63, "low"), Match("Jordan", 0.51, "none")]
    assert _library_name(tmp_path, leading, [], source="sys") == "Rey"
    # One first-sight embedding still needs a high-tier match.
    assert _library_name(tmp_path, leading, [], source="sys", established=False) is None
    # Another profile of the same person is not a rival.
    same_person = [*leading[:1], Match(" rey ", 0.6, "low"), leading[1]]
    assert _library_name(tmp_path, same_person, [], source="sys") == "Rey"


def test_close_or_weak_possible_match_stays_unnamed(tmp_path) -> None:
    close = [Match("Rey", 0.63, "low"), Match("Jordan", 0.56, "low")]
    assert _library_name(tmp_path, close, [], source="sys") is None
    weak = [Match("Rey", 0.5, "none")]
    assert _library_name(tmp_path, weak, [], source="sys") is None
    alone = [Match("Rey", 0.56, "low")]
    assert _library_name(tmp_path, alone, [], source="sys") == "Rey"


def test_mic_defaults_keep_sys_roster_closed_but_open_unrostered_mic() -> None:
    assert not _uses_roster_mode([SYS_MEMBER], "mic", ("Alice",))
    assert _uses_roster_mode([SYS_MEMBER], "sys", ("Alice",))
    assert _uses_roster_mode(
        [SYS_MEMBER, {"id": "ls:mic", "name": "Mic", "home": "mic"}],
        "mic",
        ("Alice",),
    )
    assert _uses_roster_mode([SYS_MEMBER], "mic", ())  # legacy fallback


def test_roster_fold_preserves_open_detection_only_without_a_home_member() -> None:
    roster = {"op": "roster", "members": [SYS_MEMBER]}
    detection = {
        "op": "detect",
        "entry_id": "mic-line",
        "speaker_id": "ls:7",
        "confidence": 0.9,
        "name": "Saved profile",
        "open_source": True,
    }
    open_state = fold([roster, detection], [("mic-line", "mic")])
    assert open_state.assignments["mic-line"] == "ls:7"
    assert open_state.speakers["ls:7"]["name"] == "Saved profile"
    assert open_state.speakers["ls:7"]["roster"] is False

    for home in ("mic", "any"):
        covered_roster = {
            "op": "roster",
            "members": [{**SYS_MEMBER, "home": home}],
        }
        closed_state = fold([covered_roster, detection], [("mic-line", "mic")])
        assert closed_state.assignments["mic-line"] == SYS_MEMBER["id"]
        assert "ls:7" not in closed_state.speakers


class UnitEmbedder:
    def embed(self, _pcm, _sample_rate):
        vector = np.zeros(256)
        vector[0] = 1.0
        return vector

    def close(self):
        pass


def test_sys_only_roster_does_not_force_saved_mic_default(tmp_path) -> None:
    session = Session(
        base_dir=tmp_path, name="mic-open-set", mic_speaker_defaults=["Saved"]
    )
    append_op(
        session.session_dir,
        {"op": "roster", "members": [SYS_MEMBER]},
        entries=[],
    )
    assert session.append_event(
        {
            "type": "transcript",
            "elapsed": 1.0,
            "timestamp": "2026-10-13T20:00:00",
            "text": "Synthetic Mic line.",
            "source": "mic",
        }
    )
    detector = LiveSpeakerDetector(
        embedder_factory=UnitEmbedder,
        library_loader=lambda: FakeLibrary([Match("Saved", 0.91, "high")]),
        split_enabled=False,
    )
    detector.begin(session.session_dir)
    try:
        assert detector.submit("line_1", "mic", np.ones(RATE * 2), RATE)
        deadline = time.monotonic() + 3
        mic_detects = []
        while time.monotonic() < deadline:
            ops = read_ops(session.session_dir)[0]
            mic_detects = [op for op in ops if op.get("op") == "detect"]
            if mic_detects:
                break
            time.sleep(0.005)
        assert detector.embeddings == 1
        assert [op["entry_id"] for op in mic_detects] == ["line_1"]
        assert mic_detects[0]["speaker_id"] != SYS_MEMBER["id"]
        assert mic_detects[0]["open_source"] is True
        assert mic_detects[0]["name"] == "Saved"
        folded = fold(ops, [("line_1", "mic")])
        assert folded.assignments["line_1"] == mic_detects[0]["speaker_id"]
        assert folded.speakers[mic_detects[0]["speaker_id"]]["name"] == "Saved"
    finally:
        detector.end()
        session.finalize()
