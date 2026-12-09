"""Participants roster: the speakers note drives exactly one roster op per change.

Everything runs through the real command router and journal. Members are
synthetic: A (mic), B and C (sys).
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path

import pytest

import scarecrow.native_runtime.live_speakers as live_speakers
from scarecrow.annotations import active_annotations, project_annotations
from scarecrow.capture_executor import RuntimeCommandError
from scarecrow.capture_executor.primitives import (
    ANNOTATION_TAGS,
    _annotation_snapshot_item,
)
from scarecrow.diarizer import parse_speakers_note
from scarecrow.diarizer.speakers_note import speakers_note_homes
from scarecrow.live_speaker_labels import (
    append_op,
    append_ops,
    current_source_entries,
    read_ops,
    speaker_entries,
)
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.native_runtime.live_speakers import handle_live_speaker_op
from scarecrow.runtime_protocol import (
    CommandName,
    EventName,
    RuntimeCommand,
    RuntimeErrorCode,
    RuntimeState,
)
from tests.native_pipeline_harness import native_pipeline
from tests.test_native_runtime_live_speakers import (
    _FakeLiveCapture,
    _setup_live_session,
)

NOTE = "mic:A sys:B,C"


def _nid(label: str) -> str:
    """Return a stable real UUID string for a readable test note label."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"scarecrow-test-note:{label}"))


class _NotesCapture(_FakeLiveCapture):
    """Fake capture owner keeping an annotation history like the real one."""

    def __init__(self, session_id: str) -> None:
        super().__init__(session_id)
        self.history: list[dict] = []

    def append_annotation(self, kind, text, *, source, annotation_id=None):
        event = {
            "type": "note",
            "tag": ANNOTATION_TAGS[kind],
            "text": text,
            "annotation_id": annotation_id,
        }
        self.history.append(event)
        return event

    def _mutate(self, event: dict) -> dict:
        before = project_annotations(self.history)
        self.history.append(event)
        return {"event": event, "applied": before != project_annotations(self.history)}

    def update_annotation(self, annotation_id, text, *, operation_id, source):
        return self._mutate(
            {
                "type": "annotation_update",
                "annotation_id": annotation_id,
                "operation_id": operation_id,
                "text": text,
            }
        )

    def delete_annotation(self, annotation_id, *, operation_id, source):
        return self._mutate(
            {
                "type": "annotation_delete",
                "annotation_id": annotation_id,
                "operation_id": operation_id,
            }
        )

    def annotation_snapshot(self):
        notes = active_annotations(self.history)
        return {"annotations": [_annotation_snapshot_item(n) for n in notes]}


class _Session:
    """A live session plus the coordinator whose router is under test."""

    def __init__(
        self, tmp_path: Path, *, is_live: bool = True, capture_cls=_NotesCapture
    ) -> None:
        self.dir, _ = _setup_live_session(tmp_path, entry_count=6, is_live=is_live)
        self.capture = capture_cls(str(self.dir))
        self.coordinator = RuntimeCoordinator(
            capture=self.capture, recordings_root=tmp_path
        )
        self.coordinator._state = RuntimeState.RECORDING
        self._ids = 0

    def send(self, name: CommandName, **payload):
        self._ids += 1
        return self.coordinator.dispatch(
            RuntimeCommand(name, f"req{self._ids}", payload)
        )

    def speaker(self, text: str, annotation_id: str):
        return self.send(CommandName.SPEAKER, text=text, annotation_id=annotation_id)

    def update(self, annotation_id: str, text: str):
        return self.send(
            CommandName.ANNOTATION_UPDATE,
            annotation_id=annotation_id,
            operation_id=f"op{self._ids}",
            text=text,
        )

    def delete(self, annotation_id: str):
        return self.send(
            CommandName.ANNOTATION_DELETE,
            annotation_id=annotation_id,
            operation_id=f"op{self._ids}",
        )

    def rosters(self) -> list[dict]:
        return [op for op in read_ops(self.dir)[0] if op["op"] == "roster"]

    def snapshot(self) -> dict:
        return handle_live_speaker_op(self.coordinator, {"op": "snapshot"})

    def live_speaker_events(self) -> list:
        events = self.coordinator.drain_events()
        return [e for e in events if e.name is EventName.LIVE_SPEAKERS]


def _pairs(op: dict) -> list[tuple[str, str]]:
    return [(m["name"], m["home"]) for m in op["members"]]


# ------------------------------------------------------------------ lifecycle


def test_create_update_delete_each_append_exactly_one_roster_op(tmp_path) -> None:
    s = _Session(tmp_path)
    reply = s.speaker(NOTE, _nid("n1"))
    assert reply.ok and "warnings" not in reply.payload
    assert len(s.rosters()) == 1
    assert _pairs(s.rosters()[0]) == [("A", "mic"), ("B", "sys"), ("C", "sys")]
    snap = s.snapshot()
    assert [m["name"] for m in snap["roster"]] == ["A", "B", "C"]
    assert [sp["name"] for sp in snap["speakers"]] == ["A", "B", "C"]

    assert s.update(_nid("n1"), "mic:A sys:B").ok
    assert len(s.rosters()) == 2
    assert _pairs(s.rosters()[1]) == [("A", "mic"), ("B", "sys")]
    assert [m["name"] for m in s.snapshot()["roster"]] == ["A", "B"]

    assert s.delete(_nid("n1")).ok
    assert len(s.rosters()) == 3
    assert s.rosters()[2]["members"] == []
    assert "roster" not in s.snapshot()  # open-set again


def test_each_change_emits_one_live_speakers_event(tmp_path) -> None:
    s = _Session(tmp_path)
    s.coordinator.drain_events()
    s.speaker(NOTE, _nid("n1"))
    events = s.live_speaker_events()
    assert len(events) == 1 and len(events[0].payload["roster"]) == 3


def test_unchanged_note_appends_nothing(tmp_path) -> None:
    s = _Session(tmp_path)
    s.speaker(NOTE, _nid("n1"))
    s.coordinator.drain_events()
    assert s.update(_nid("n1"), NOTE).ok  # same text
    assert s.speaker("mic:A,sys:B,C", _nid("n2")).ok  # same members, other spelling
    assert len(s.rosters()) == 1
    # Deleting the duplicate falls back to the first note: same members again.
    assert s.delete(_nid("n2")).ok and len(s.rosters()) == 1


def test_editing_an_older_note_leaves_the_effective_roster_alone(tmp_path) -> None:
    s = _Session(tmp_path)
    s.speaker(NOTE, _nid("n1"))
    s.speaker("mic:A sys:B", _nid("n2"))  # the latest note wins
    assert len(s.rosters()) == 2
    assert s.update(_nid("n1"), "mic:A sys:C").ok
    assert s.delete(_nid("n1")).ok
    assert len(s.rosters()) == 2
    # Deleting the latest note falls back to the previous note's members.
    s.speaker("mic:A sys:C", _nid("n3"))
    assert s.delete(_nid("n3")).ok
    assert [p[0] for p in _pairs(s.rosters()[-1])] == ["A", "B"]


def test_other_annotations_never_touch_the_roster(tmp_path) -> None:
    s = _Session(tmp_path)
    s.speaker(NOTE, _nid("n1"))
    s.coordinator.drain_events()
    assert s.send(CommandName.NOTE, text="remember", annotation_id=_nid("x1")).ok
    assert s.update(_nid("x1"), "remember more").ok and s.delete(_nid("x1")).ok
    assert s.update("missing", "text").ok
    assert len(s.rosters()) == 1
    assert s.live_speaker_events() == []


def test_capture_owner_without_annotation_listing_uses_the_note_text(tmp_path) -> None:
    class Bare(_FakeLiveCapture):
        def append_annotation(self, kind, text, *, source, annotation_id=None):
            return {"kind": kind, "text": text}

    s = _Session(tmp_path, capture_cls=Bare)
    assert s.speaker(NOTE, _nid("n1")).ok
    assert [_pairs(op) for op in s.rosters()] == [
        [("A", "mic"), ("B", "sys"), ("C", "sys")]
    ]


def test_roster_failure_never_fails_the_note(tmp_path) -> None:
    s = _Session(tmp_path, is_live=False)  # no .active marker: roster refused
    reply = s.speaker(NOTE, _nid("n1"))
    assert reply.ok and reply.payload["warnings"] == ["roster_unavailable"]
    assert [n["text"] for n in active_annotations(s.capture.history)] == [NOTE]
    assert s.rosters() == []


# ------------------------------------------------------------------- limit


def _names(count: int) -> str:
    return ",".join(f"P{n}" for n in range(count))


def test_more_than_twelve_names_warns_and_stays_open_set(tmp_path) -> None:
    s = _Session(tmp_path)
    reply = s.speaker(_names(13), _nid("n1"))
    assert reply.ok
    assert reply.payload["warnings"] == ["participants_over_limit"]
    assert s.rosters() == [] and "roster" not in s.snapshot()
    direct = handle_live_speaker_op(s.coordinator, {"op": "roster", "note": _names(13)})
    assert direct["warnings"] == ["participants_over_limit"]
    assert direct["op_id"] is None and s.rosters() == []


def test_twelve_names_are_accepted_and_duplicates_dedupe_before_counting(
    tmp_path,
) -> None:
    s = _Session(tmp_path)
    assert "warnings" not in s.speaker(_names(12), _nid("n1")).payload
    assert len(s.rosters()[0]["members"]) == 12
    t = _Session(tmp_path / "dup")
    assert "warnings" not in t.speaker(_names(12) + ",p0,P11", _nid("n1")).payload
    assert len(t.rosters()[0]["members"]) == 12


def test_roster_rejects_client_split_but_allows_detector_split_and_rejoin(
    tmp_path,
) -> None:
    def add_words(session_dir: Path) -> str:
        path = session_dir / "transcript.jsonl"
        lines = [json.loads(line) for line in path.read_text().splitlines()]
        entries = current_source_entries(session_dir)
        entry_id = entries[0].entry_id
        lines[0]["words"] = [[0.0, 0.4, "First"], [0.4, 0.8, "second"]]
        path.write_text("".join(json.dumps(line) + "\n" for line in lines))
        return entry_id

    roster_session = _Session(tmp_path / "roster")
    entry_id = add_words(roster_session.dir)
    assert roster_session.speaker(NOTE, _nid("n1")).ok
    journal = roster_session.dir / "speaker_ops.jsonl"
    before = journal.read_bytes()
    with pytest.raises(RuntimeCommandError) as caught:
        handle_live_speaker_op(
            roster_session.coordinator,
            {"op": "split", "entry_id": entry_id, "at_words": [1]},
        )
    assert caught.value.code is RuntimeErrorCode.INVALID_COMMAND
    assert journal.read_bytes() == before

    append_ops(
        roster_session.dir,
        [{"op": "split", "entry_id": entry_id, "at_words": [1]}],
        entries=speaker_entries(current_source_entries(roster_session.dir)),
    )
    assert roster_session.snapshot()["splits"] == {entry_id: [1]}
    rejoined = handle_live_speaker_op(
        roster_session.coordinator, {"op": "unsplit", "entry_id": entry_id}
    )
    assert rejoined["splits"] == {}

    open_session = _Session(tmp_path / "open")
    open_entry = add_words(open_session.dir)
    opened = handle_live_speaker_op(
        open_session.coordinator,
        {"op": "split", "entry_id": open_entry, "at_words": [1]},
    )
    assert opened["splits"] == {open_entry: [1]}


def test_over_limit_update_returns_to_open_set_and_undo_restores(tmp_path) -> None:
    """With a roster active, 13 names append an empty roster (open-set again)."""
    s = _Session(tmp_path)
    s.speaker(NOTE, _nid("n1"))
    reply = s.update(_nid("n1"), _names(13))
    assert reply.ok and reply.payload["warnings"] == ["participants_over_limit"]
    assert len(s.rosters()) == 2 and s.rosters()[1]["members"] == []
    assert "roster" not in s.snapshot()
    # A repeat while already open-set appends nothing but still warns.
    again = s.update(_nid("n1"), _names(14))
    assert again.payload["warnings"] == ["participants_over_limit"]
    assert len(s.rosters()) == 2
    # Undoing the empty roster restores the previous closed set.
    append_op(s.dir, {"op": "undo", "target_op_id": s.rosters()[1]["op_id"]})
    assert [m["name"] for m in s.snapshot()["roster"]] == ["A", "B", "C"]


# ----------------------------------------------------------------- parsing


@pytest.mark.parametrize(
    ("note", "expected"),
    [
        (NOTE, [("A", "mic"), ("B", "sys"), ("C", "sys")]),
        ("A,B,C", [("A", "any"), ("B", "any"), ("C", "any")]),
        ("A sys:B,C", [("B", "sys"), ("C", "sys"), ("A", "any")]),
        ("mic:A B", [("A", "mic"), ("B", "any")]),
        ("A and B & C", [("A", "any"), ("B", "any"), ("C", "any")]),
        ('sys:"Dr B",C', [("Dr B", "sys"), ("C", "sys")]),
        ("mic:A sys:a,B,b", [("A", "mic"), ("B", "sys")]),
        ("sys:B,C mic:A", [("A", "mic"), ("B", "sys"), ("C", "sys")]),
        ("and", []),
    ],
)
def test_note_parses_to_homes(tmp_path, note, expected) -> None:
    s = _Session(tmp_path)
    assert s.speaker(note, _nid("n1")).ok
    got = _pairs(s.rosters()[-1]) if s.rosters() else []
    assert got == expected


def test_note_parser_keeps_its_existing_behavior() -> None:
    info = parse_speakers_note("mic:A B")  # bare names after mic: stay dropped
    assert (info.mic_speakers, info.sys_speakers) == (["A"], [])
    info = parse_speakers_note("A,B sys:C")
    assert (info.mic_speakers, info.sys_speakers) == (["A", "B"], ["C"])
    assert speakers_note_homes("") == []


# ---------------------------------------------------------------------- ids


def _detect_new(session_dir, entry_id: str):
    return append_op(
        session_dir,
        {"op": "detect", "entry_id": entry_id, "confidence": 0.5},
        create_new=True,
    )


def _entry_ids(session_dir) -> list[str]:
    return [eid for eid, _ in speaker_entries(current_source_entries(session_dir))]


def test_roster_ids_never_reuse_a_labeled_id(tmp_path) -> None:
    s = _Session(tmp_path)
    eids = _entry_ids(s.dir)
    used = {str(_detect_new(s.dir, eids[i])["speaker_id"]) for i in range(2)}
    assert used == {"ls:1", "ls:2"}
    append_op(s.dir, {"op": "label", "speaker_id": "ls:2", "name": "B"})
    s.speaker(NOTE, _nid("n1"))
    ids = [m["id"] for m in s.rosters()[0]["members"]]
    assert ids == ["ls:3", "ls:4", "ls:5"]  # B got a fresh id, not ls:2
    s.update(_nid("n1"), "mic:A sys:B")
    later = [m["id"] for m in s.rosters()[1]["members"]]
    assert later == ["ls:6", "ls:7"] and not set(later) & (used | set(ids))


def _introduced_ids(session_dir) -> list[str]:
    """Every id a detect (create_new) or roster op brought into the journal."""
    found: list[str] = []
    for op in read_ops(session_dir)[0]:
        if op["op"] == "detect":
            found.append(op["speaker_id"])
        elif op["op"] == "roster":
            found += [m["id"] for m in op["members"]]
    return found


def test_roster_is_built_under_the_journal_lock(tmp_path, monkeypatch) -> None:
    """A detector append cannot slip in between id allocation and the write."""
    s = _Session(tmp_path)
    eid = _entry_ids(s.dir)[0]
    outcome: list[object] = []

    def detector() -> None:
        try:
            outcome.append(_detect_new(s.dir, eid)["speaker_id"])
        except ValueError as exc:  # create_new is refused once a roster is active
            outcome.append(exc)

    thread = threading.Thread(target=detector)
    build = live_speakers.roster_op_from_names

    def building(entries, ops):
        thread.start()
        thread.join(0.3)
        assert thread.is_alive(), "detector ran while the roster op was being built"
        return build(entries, ops)

    monkeypatch.setattr(live_speakers, "roster_op_from_names", building)
    assert s.speaker(NOTE, _nid("n1")).ok
    thread.join(5)
    assert not thread.is_alive() and len(outcome) == 1
    ids = _introduced_ids(s.dir)
    assert len(ids) == len(set(ids)) and {"ls:1", "ls:2", "ls:3"} <= set(ids)


def test_concurrent_detector_appends_never_duplicate_an_id(tmp_path) -> None:
    s = _Session(tmp_path)
    eids = _entry_ids(s.dir)
    stop, errors, created = threading.Event(), [], []

    def detector() -> None:
        index = 0
        while not stop.is_set():
            try:
                created.append(_detect_new(s.dir, eids[index % len(eids)]))
                index += 1
            except ValueError:  # a roster is active right now
                stop.wait(0.001)
            except Exception as exc:  # pragma: no cover - the failure being tested
                errors.append(exc)
                return

    thread = threading.Thread(target=detector)
    thread.start()
    try:
        for index in range(10):
            # roster, raced by the detector
            assert s.speaker(NOTE, _nid(f"n{index}")).ok
            assert s.delete(_nid(f"n{index}")).ok  # open-set again
        deadline = time.monotonic() + 10
        while len(created) < 3 and not errors and time.monotonic() < deadline:
            stop.wait(0.01)
    finally:
        stop.set()
        thread.join(10)
    assert not errors and not thread.is_alive() and len(created) >= 3
    ids = _introduced_ids(s.dir)
    assert len(ids) == len(set(ids))
    assert len(s.rosters()) == 20


async def test_real_capture_owner_journals_and_clears_the_roster(tmp_path) -> None:
    async with native_pipeline(with_runtime=True, recordings_dir=tmp_path) as owner:
        runtime, session_dir = owner._runtime, owner.session.session_dir

        def send(name, **payload):
            reply = runtime.dispatch(RuntimeCommand(name, name.value, payload))
            assert reply.ok, reply.error
            return reply.payload

        assert "warnings" not in send(
            CommandName.SPEAKER, text=NOTE, annotation_id=_nid("n1")
        )
        send(
            CommandName.ANNOTATION_UPDATE,
            annotation_id=_nid("n1"),
            operation_id="u1",
            text="mic:A",
        )
        send(CommandName.ANNOTATION_DELETE, annotation_id=_nid("n1"), operation_id="d1")
        members = [op["members"] for op in read_ops(session_dir)[0]]
        assert [[m["name"] for m in group] for group in members] == [
            ["A", "B", "C"],
            ["A"],
            [],
        ]


def test_org_only_runtime_metadata_keeps_roster_and_bind_ids(tmp_path):
    session = _Session(tmp_path)
    assert session.speaker(NOTE, _nid("participants")).ok
    snap = session.snapshot()
    member = snap["roster"][0]
    metadata = {
        **snap["participant_metadata_context"],
        "participants": [
            {
                "participant_id": str(uuid.uuid4()),
                "revision": 0,
                "member_id": member["id"],
                "name": member["name"],
                "home": member["home"],
                "organization": "Synthetic org",
                "organizationRole": "internal",
            }
        ],
    }
    before = read_ops(session.dir)[0]
    reply = handle_live_speaker_op(
        session.coordinator, {"op": "participant_metadata", "metadata": metadata}
    )
    assert reply["roster"] == snap["roster"]
    assert reply["participant_metadata"] == metadata
    after = read_ops(session.dir)[0]
    assert [op for op in before if op["op"] in {"roster", "bind"}] == [
        op for op in after if op["op"] in {"roster", "bind"}
    ]
    with pytest.raises(RuntimeCommandError, match="stale participant revision"):
        handle_live_speaker_op(
            session.coordinator, {"op": "participant_metadata", "metadata": metadata}
        )
    assert session.update(_nid("participants"), "mic:Renamed sys:B,C").ok
    assert session.snapshot()["participant_metadata"]["participants"] == []
