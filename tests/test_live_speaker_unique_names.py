"""One named person per session, even across detector restarts and sources."""

import queue

import numpy as np
import pytest

from scarecrow.live_speaker_detection import LiveSpeakerDetector, _Session
from scarecrow.live_speaker_journal_view import JournalView, session_fold
from scarecrow.live_speaker_labels import (
    append_backfill,
    append_op,
    journal_transaction,
    read_ops,
    speaker_entries,
    validate_op,
)
from scarecrow.live_speaker_names import named_speaker
from scarecrow.live_speaker_roster import roster_op_from_names
from tests.test_mic_default_identity import _append_turns, _session

ENTRIES = [("first", "sys"), ("second", "sys"), ("third", "mic")]


def detect(entry, speaker=None, name=None):
    op = {"op": "detect", "entry_id": entry, "confidence": 0.99}
    if speaker is not None:
        op["speaker_id"] = speaker
    if name is not None:
        op["name"] = name
    return op


def named_voice(path, name="Dave"):
    op = append_op(path, detect("first"), entries=ENTRIES, create_new=True)
    append_op(
        path,
        {"op": "label", "speaker_id": op["speaker_id"], "name": name},
        entries=ENTRIES,
    )
    return op["speaker_id"]


@pytest.mark.parametrize(
    "library_name", ["Dave", "dave", "  DAVE  ", "\uff24\uff41\uff56\uff45"]
)
def test_library_match_reuses_human_name_after_detector_restart(tmp_path, library_name):
    sid = named_voice(tmp_path)
    detector = LiveSpeakerDetector(library_loader=lambda: None)
    state = _Session(tmp_path, queue.Queue())
    state.entry_sources = dict(ENTRIES)
    detector._session = state
    detector._library_name = lambda *_, **__: library_name
    detector._emit_detect(state, "second", "sys", np.eye(32)[0])
    detector._emit_detect(state, "third", "mic", np.eye(32)[1])
    ops = read_ops(tmp_path)[0]
    later = [op for op in ops if op.get("entry_id") in {"second", "third"}]
    assert len(later) == 2
    assert {op["speaker_id"] for op in later} == {sid}
    assert {op["name"] for op in later} == {"Dave"}
    folded = session_fold(tmp_path, ops, ENTRIES)
    assert sum(info["name"] == "Dave" for info in folded.speakers.values()) == 1


def test_existing_unnamed_cluster_and_backfill_reuse_named_identity(tmp_path):
    sid = named_voice(tmp_path)
    append_op(tmp_path, detect("second", "ls:2"), entries=ENTRIES)
    with journal_transaction(tmp_path) as handle:
        results = append_backfill(
            tmp_path,
            [detect("second", "ls:2", "Dave"), detect("third", "ls:3", "dave")],
            entries=ENTRIES,
            transaction=handle,
        )
    assert all(isinstance(op, dict) and op["speaker_id"] == sid for op in results)


def test_duplicate_manual_name_is_rejected_atomically(tmp_path):
    named_voice(tmp_path)
    append_op(tmp_path, detect("second", "ls:2"), entries=ENTRIES)
    before = read_ops(tmp_path)[0]
    with pytest.raises(ValueError, match="already exists"):
        append_op(
            tmp_path,
            {"op": "label", "speaker_id": "ls:2", "name": " dave "},
            entries=ENTRIES,
        )
    with pytest.raises(ValueError, match="already exists"):
        append_op(
            tmp_path,
            {"op": "assign", "entry_id": "second", "scope": "turn"},
            entries=ENTRIES,
            create_new=True,
            name="\uff24\uff41\uff56\uff45",
        )
    assert read_ops(tmp_path)[0] == before


def test_rename_and_undo_release_only_the_effective_name(tmp_path):
    sid = named_voice(tmp_path)
    renamed = append_op(
        tmp_path, {"op": "label", "speaker_id": sid, "name": "Robert"}, entries=ENTRIES
    )
    result = append_op(
        tmp_path, detect("second", name="Dave"), entries=ENTRIES, create_new=True
    )
    assert result["speaker_id"] != sid
    # A contradictory library name cannot rename the human's Robert identity.
    result = append_op(tmp_path, detect("third", sid, "Dave"), entries=ENTRIES)
    assert result["speaker_id"] == sid and "name" not in result
    # Undo cannot reintroduce a duplicate; release the competing name first.
    with pytest.raises(ValueError, match="duplicate name"):
        append_op(
            tmp_path, {"op": "undo", "target_op_id": renamed["op_id"]}, entries=ENTRIES
        )
    append_op(
        tmp_path,
        {"op": "label", "speaker_id": "ls:2", "name": "Other"},
        entries=ENTRIES,
    )
    append_op(
        tmp_path, {"op": "undo", "target_op_id": renamed["op_id"]}, entries=ENTRIES
    )
    result = append_op(
        tmp_path, detect("third", name="Dave"), entries=ENTRIES, create_new=True
    )
    assert result["speaker_id"] == sid


def test_configured_mic_identity_is_reused_for_recognized_system_voice(tmp_path):
    session = _session(tmp_path)
    entries = speaker_entries(_append_turns(session))
    result = append_op(
        session.session_dir,
        detect(entries[1][0], name="Dave"),
        entries=entries,
        create_new=True,
    )
    assert result["speaker_id"] == "ls:mic"
    with pytest.raises(ValueError, match="already exists"):
        append_op(
            session.session_dir,
            {"op": "assign", "entry_id": entries[1][0], "scope": "turn"},
            entries=entries,
            create_new=True,
            name="Dave",
        )
    session.release_active_marker()


def test_system_roster_reuses_the_configured_person_and_resumes(tmp_path):
    session = _session(tmp_path)
    entries = speaker_entries(_append_turns(session))
    roster = roster_op_from_names([("dave", "sys")], [])
    append_op(session.session_dir, roster, entries=entries)
    ops = read_ops(session.session_dir)[0]
    view = JournalView(ops, {"mic": "Dave"})
    folded = view.state(entries)
    assert len(folded.speakers) == 1
    assert set(folded.assignments.values()) == {roster["members"][0]["id"]}
    append_op(
        session.session_dir,
        detect(entries[1][0], roster["members"][0]["id"], "Dave"),
        entries=entries,
    )
    ops = read_ops(session.session_dir)[0]
    assert view.extend(ops)
    assert view.state(entries) == session_fold(session.session_dir, ops, entries)
    assert len(view.state(entries).speakers) == 1
    session.release_active_marker()


def test_roster_names_use_the_same_normalized_uniqueness_rule():
    with pytest.raises(ValueError, match="unique"):
        validate_op(
            {
                "op": "roster",
                "members": [
                    {"id": "ls:1", "name": "Dave Smith", "home": "mic"},
                    {
                        "id": "ls:2",
                        "name": "\uff24\uff21\uff36\uff25  Smith",
                        "home": "sys",
                    },
                ],
            }
        )


def test_roster_name_does_not_override_human_rename_of_configured_mic(tmp_path):
    session = _session(tmp_path)
    entries = speaker_entries(_append_turns(session))
    append_op(
        session.session_dir,
        {"op": "label", "speaker_id": "ls:mic", "name": "Bob"},
        entries=entries,
    )
    roster = roster_op_from_names([("Dave", "sys")], read_ops(session.session_dir)[0])
    append_op(session.session_dir, roster, entries=entries)
    ops = read_ops(session.session_dir)[0]
    expected = {"Bob", "Dave"}
    full = session_fold(session.session_dir, ops, entries)
    assert {info["name"] for info in full.speakers.values()} == expected
    assert full.assignments[entries[0][0]] == "ls:mic"
    view = JournalView(ops, {"mic": "Dave"})
    assert view.state(entries) == full
    session.release_active_marker()


def test_manual_separation_is_not_undone_by_a_taken_library_name(tmp_path):
    original = named_voice(tmp_path)
    manual = append_op(
        tmp_path,
        {"op": "assign", "entry_id": "second", "scope": "turn"},
        entries=ENTRIES,
        create_new=True,
    )["speaker_id"]
    result = append_op(tmp_path, detect("third", manual, "Dave"), entries=ENTRIES)
    assert result["speaker_id"] == manual and "name" not in result
    state = session_fold(tmp_path, read_ops(tmp_path)[0], ENTRIES)
    assert state.assignments["second"] == manual
    assert state.speakers[original]["name"] == "Dave"
    assert state.speakers[manual]["name"] != "Dave"


def test_saved_name_selection_reuses_the_normalized_session_identity(tmp_path):
    """A saved-name choice targets the existing person, never a second same name."""
    sid = named_voice(tmp_path, name="Dave")
    append_op(tmp_path, detect("second", "ls:2"), entries=ENTRIES)
    state = session_fold(tmp_path, read_ops(tmp_path)[0], ENTRIES)
    assert named_speaker(state, " \uff24\uff21\uff36\uff25 ") == sid

    append_op(
        tmp_path,
        {"op": "assign", "entry_id": "second", "speaker_id": sid, "scope": "turn"},
        entries=ENTRIES,
    )
    folded = session_fold(tmp_path, read_ops(tmp_path)[0], ENTRIES)
    assert folded.assignments["second"] == sid
    assert sum(info["name"] == "Dave" for info in folded.speakers.values()) == 1
    assert "ls:2" not in folded.speakers or folded.speakers["ls:2"]["name"] != "Dave"


def test_concurrent_named_detections_share_one_identity(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(
                append_op,
                tmp_path,
                detect(entry, name="Dave"),
                entries=ENTRIES,
                create_new=True,
            )
            for entry in ("first", "second")
        ]
        results = [future.result(timeout=10) for future in futures]
    assert len({result["speaker_id"] for result in results}) == 1
