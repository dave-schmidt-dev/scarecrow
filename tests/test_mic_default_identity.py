"""Synthetic coverage for the explicit per-session Mic identity fallback."""

from __future__ import annotations

import json

import pytest

from scarecrow.live_speaker_journal_view import JournalView, session_fold
from scarecrow.live_speaker_labels import (
    append_op,
    fold,
    read_ops,
    snapshot,
    speaker_entries,
)
from scarecrow.live_speaker_roster import check_admission, roster_op_from_names
from scarecrow.mic_speaker_defaults import (
    normalize_mic_speaker_default_identity,
    read_session_mic_speaker_default_identity,
)
from scarecrow.recording_document_projection import project_recording_document
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.recording_effective_snapshot import effective_snapshot_for_document
from scarecrow.recording_export.render import ExportOptions, render_export
from scarecrow.recording_voice_assignments import (
    live_journal_view,
    publish_live_speakers,
)
from scarecrow.runtime_protocol import CommandName, RuntimeCommand
from scarecrow.session import Session
from scarecrow.summarizer.generation_inputs import summary_events


def _session(tmp_path, name="meeting", identity="Dave", **kwargs):
    return Session(
        base_dir=tmp_path,
        name=name,
        mic_speaker_default_identity=identity,
        **kwargs,
    )


def _append_turns(session):
    assert session.append_event(
        {"type": "transcript", "source": "mic", "elapsed": 1.0, "text": "Mic words"}
    )
    assert session.append_event(
        {"type": "transcript", "source": "sys", "elapsed": 2.0, "text": "Room words"}
    )
    from scarecrow.live_source_entries import current_source_entries

    return current_source_entries(session.session_dir)


def test_new_identity_is_validated_and_never_inferred_from_legacy_mic_preferences(
    tmp_path,
):
    assert normalize_mic_speaker_default_identity("  Dave   Schmidt ") == "Dave Schmidt"
    with pytest.raises(ValueError):
        normalize_mic_speaker_default_identity("bad\u0001name")
    RuntimeCommand(
        CommandName.START,
        payload={"mic_speaker_default_identity": "Dave"},
    )
    with pytest.raises(ValueError):
        RuntimeCommand(
            CommandName.START,
            payload={"mic_speaker_default_identity": "bad\u0001name"},
        )

    new = _session(tmp_path, "new")
    legacy = _session(tmp_path, "legacy", identity=None, mic_speaker_defaults=["Dave"])
    assert read_session_mic_speaker_default_identity(new.session_dir) == "Dave"
    assert read_session_mic_speaker_default_identity(legacy.session_dir) is None
    legacy_entries = _append_turns(legacy)
    legacy_state = session_fold(legacy.session_dir, [], speaker_entries(legacy_entries))
    assert legacy_state.speakers["ls:mic"]["name"] == "Mic speaker"
    assert legacy_state.speakers["ls:mic"].get("configured") is not True
    new.finalize()
    legacy.finalize()


def test_no_detection_default_and_sys_only_roster_keep_sources_separate(
    tmp_path,
):
    session = _session(tmp_path)
    entries = _append_turns(session)
    mic_id, sys_id = entries[0].entry_id, entries[1].entry_id
    roster = roster_op_from_names([("Room Guest", "sys")], [])
    written = append_op(session.session_dir, roster, entries=speaker_entries(entries))
    ops, skipped = read_ops(session.session_dir)
    assert not skipped and written["op"] == "roster"

    state = session_fold(session.session_dir, ops, speaker_entries(entries))
    snapshot_payload = snapshot(state)
    speakers = {speaker["id"]: speaker for speaker in snapshot_payload["speakers"]}
    assert state.assignments[mic_id] == "ls:mic"
    assert state.assignments[sys_id] == "ls:1"
    assert state.roster_prior == {"mic": "ls:mic", "sys": "ls:1"}
    assert speakers["ls:mic"] == {
        "id": "ls:mic",
        "name": "Dave",
        "human": False,
        "color_index": speakers["ls:mic"]["color_index"],
        "default": True,
        "configured": True,
        "provisional": False,
        "roster": False,
    }

    view = live_journal_view(ops, entries, session_dir=session.session_dir)
    assert view.names == {mic_id: ("Dave", True), sys_id: ("Room Guest", True)}
    assert view.attendees == ("Room Guest",)
    assert view.configured_entries == frozenset({mic_id})
    session.finalize()


def test_explicit_mic_roster_takes_priority_over_configured_default(tmp_path):
    session = _session(tmp_path)
    entries = _append_turns(session)
    mic_id = entries[0].entry_id
    roster = roster_op_from_names([("Bea", "mic"), ("Room Guest", "sys")], [])
    ops = [append_op(session.session_dir, roster, entries=speaker_entries(entries))]

    state = session_fold(session.session_dir, ops, speaker_entries(entries))
    view = live_journal_view(ops, entries, session_dir=session.session_dir)

    assert state.assignments[mic_id] == "ls:1"
    assert state.roster_prior["mic"] == "ls:1"
    assert "ls:mic" not in state.speakers
    assert view.names[mic_id] == ("Bea", True)
    assert mic_id not in view.configured_entries
    session.finalize()


def test_configured_target_survives_recognition_missing_lines_and_canonical_names():
    defaults = {"mic": "Dave"}
    entries = [("mic-1", "mic"), ("sys-1", "sys")]
    detected = {
        "op": "detect",
        "entry_id": "mic-1",
        "speaker_id": "ls:1",
        "name": "Bea",
        "confidence": 0.99,
    }
    recognized = fold([detected], entries, source_default_names=defaults)
    assert recognized.assignments["mic-1"] == "ls:1"
    assert recognized.speakers["ls:mic"]["name"] == "Dave"
    assert recognized.speakers["ls:mic"]["configured"] is True

    no_mic_lines = fold([], [("sys-1", "sys")], source_default_names=defaults)
    assert no_mic_lines.speakers["ls:mic"]["configured"] is True
    assert no_mic_lines.speakers["ls:mic"]["name"] == "Dave"

    merged_and_labeled = fold(
        [
            {
                "op": "detect",
                "entry_id": "prior-line",
                "speaker_id": "ls:1",
                "name": "Bea",
            },
            {"op": "merge", "from_speaker_id": "ls:mic", "into_speaker_id": "ls:1"},
            {"op": "label", "speaker_id": "ls:1", "name": "Bea"},
        ],
        [],
        source_default_names=defaults,
    )
    assert "ls:mic" not in merged_and_labeled.speakers
    assert merged_and_labeled.speakers["ls:1"]["name"] == "Bea"
    assert merged_and_labeled.speakers["ls:1"]["human"] is True
    assert merged_and_labeled.speakers["ls:1"]["configured"] is True


def test_sys_only_roster_configured_target_matches_full_and_resume():
    defaults = {"mic": "Dave"}
    entries = [("mic-1", "mic"), ("sys-1", "sys")]
    roster = roster_op_from_names([("Room Guest", "sys")], [])
    detected = {
        "op": "detect",
        "entry_id": "mic-1",
        "speaker_id": "ls:1",
        "name": "Room Guest",
        "confidence": 0.99,
    }
    ops = [roster, detected]
    view = JournalView(ops, defaults)
    resumed = view.state(entries)
    full = fold(ops, entries, source_default_names=defaults)
    assert resumed == full
    assert resumed.assignments["mic-1"] == "ls:1"
    assert resumed.roster_prior["mic"] == "ls:mic"
    assert resumed.speakers["ls:mic"]["configured"] is True
    check_admission(
        {"op": "assign", "entry_id": "sys-1", "speaker_id": "ls:mic", "scope": "turn"},
        resumed,
        ops,
    )

    later = {
        "op": "detect",
        "entry_id": "sys-1",
        "speaker_id": "ls:1",
        "confidence": 0.99,
    }
    later_ops = [*ops, later]
    assert view.extend(later_ops)
    resumed_after_append = view.state(entries)
    assert view.resumes == 1
    assert resumed_after_append == fold(
        later_ops, entries, source_default_names=defaults
    )
    assert resumed_after_append.speakers["ls:mic"]["configured"] is True


def test_live_summary_speaker_ids_contain_session_fold_failure(tmp_path, monkeypatch):
    import scarecrow.live_speaker_journal_view as journal_view
    from scarecrow.live_summary import LiveSummaryScheduler

    scheduler = LiveSummaryScheduler(gguf_path=tmp_path / "unused.gguf")
    scheduler._session_dir = tmp_path
    scheduler._entries = [("mic-1", "mic")]

    def fail_session_fold(*_args, **_kwargs):
        raise RuntimeError("synthetic fold failure")

    monkeypatch.setattr(journal_view, "session_fold", fail_session_fold)
    assert scheduler._speaker_ids() == {"mic-1": "unknown"}


def test_configured_identity_is_an_explicit_assignment_target_and_undo_restores_roster(
    tmp_path,
):
    session = _session(tmp_path)
    entries = _append_turns(session)
    mic_id, sys_id = entries[0].entry_id, entries[1].entry_id
    roster = roster_op_from_names([("Room Guest", "sys")], [])
    append_op(session.session_dir, roster, entries=speaker_entries(entries))
    assigned = append_op(
        session.session_dir,
        {
            "op": "assign",
            "entry_id": sys_id,
            "speaker_id": "ls:mic",
            "scope": "turn",
        },
        entries=speaker_entries(entries),
    )
    ops, _ = read_ops(session.session_dir)
    corrected = session_fold(session.session_dir, ops, speaker_entries(entries))
    assert corrected.assignments[sys_id] == "ls:mic"
    assert sys_id in corrected.human_entries
    corrected_view = live_journal_view(ops, entries, session_dir=session.session_dir)
    assert corrected_view.names[sys_id] == ("Dave", False)
    assert corrected_view.names[mic_id] == ("Dave", True)
    assert sys_id in corrected_view.configured_entries

    session.finalize()
    session.release_active_marker()
    store = RecordingDocumentStore(tmp_path)
    assert (
        publish_live_speakers(store, "meeting", session_dir=session.session_dir)
        is not None
    )
    published = store.load_document("meeting").entry_voice_overrides
    assert published[sys_id]["provenance"] == "human"
    assert mic_id not in published, (
        "The untouched Mic fallback is never published as a decision"
    )

    append_op(
        session.session_dir,
        {"op": "undo", "target_op_id": assigned["op_id"]},
        entries=speaker_entries(entries),
    )
    ops, _ = read_ops(session.session_dir)
    restored = session_fold(session.session_dir, ops, speaker_entries(entries))
    assert restored.assignments[sys_id] == "ls:1"
    assert sys_id not in restored.human_entries

    # The generic source placeholder is not a configured assignment target.
    with pytest.raises(ValueError, match="roster member"):
        from scarecrow.live_speaker_roster import check_admission

        check_admission(
            {
                "op": "assign",
                "entry_id": sys_id,
                "speaker_id": "ls:sys",
                "scope": "turn",
            },
            restored,
            ops,
        )


@pytest.mark.parametrize("new_home", ["mic", "any"])
def test_configured_identity_pin_survives_mic_or_any_roster_addition(
    tmp_path, new_home
):
    session = _session(tmp_path)
    entries = _append_turns(session)
    mic_id, sys_id = entries[0].entry_id, entries[1].entry_id
    roster = roster_op_from_names([("Room Guest", "sys")], [])
    append_op(session.session_dir, roster, entries=speaker_entries(entries))
    assigned = append_op(
        session.session_dir,
        {
            "op": "assign",
            "entry_id": sys_id,
            "speaker_id": "ls:mic",
            "scope": "turn",
        },
        entries=speaker_entries(entries),
    )
    ops, _ = read_ops(session.session_dir)

    # A live fold has already seen the explicit pin when Participants changes.
    defaults = {"mic": "Dave"}
    resumed_view = JournalView(ops, defaults)
    before_roster = resumed_view.state(speaker_entries(entries))
    assert before_roster.speakers["ls:mic"]["configured"] is True

    added_roster = roster_op_from_names([("Room Guest", "sys"), ("Bea", new_home)], ops)
    append_op(session.session_dir, added_roster, entries=speaker_entries(entries))
    ops, _ = read_ops(session.session_dir)
    assert not resumed_view.extend(ops)
    resumed_view = JournalView(ops, defaults)
    after_roster = resumed_view.state(speaker_entries(entries))
    assert after_roster == fold(
        ops, speaker_entries(entries), source_default_names=defaults
    )
    assert after_roster.assignments[sys_id] == "ls:mic"
    assert after_roster.speakers["ls:mic"]["configured"] is True
    assert after_roster.roster_prior["mic"] != "ls:mic"
    assert after_roster.assignments[mic_id] != "ls:mic"

    # A later detect resumes after the roster rebuild and remains equal to a full fold.
    member_id = added_roster["members"][1]["id"]
    append_op(
        session.session_dir,
        {
            "op": "detect",
            "entry_id": sys_id,
            "speaker_id": member_id,
            "confidence": 0.99,
        },
        entries=speaker_entries(entries),
    )
    ops, _ = read_ops(session.session_dir)
    assert resumed_view.extend(ops)
    resumed = resumed_view.state(speaker_entries(entries))
    assert resumed_view.resumes == 1
    assert resumed == fold(ops, speaker_entries(entries), source_default_names=defaults)

    corrected = session_fold(session.session_dir, ops, speaker_entries(entries))
    assert corrected.assignments[sys_id] == "ls:mic"
    assert sys_id in corrected.human_entries
    corrected_view = live_journal_view(ops, entries, session_dir=session.session_dir)
    assert corrected_view.names[sys_id] == ("Dave", False)
    assert corrected_view.names[mic_id][0] != "Dave"
    assert corrected_view.names[mic_id][1] is True
    assert sys_id in corrected_view.configured_entries

    session.finalize()
    session.release_active_marker()
    store = RecordingDocumentStore(tmp_path)
    assert (
        publish_live_speakers(store, "meeting", session_dir=session.session_dir)
        is not None
    )
    published = store.load_document("meeting").entry_voice_overrides
    assert published[sys_id]["provenance"] == "human"
    published_snapshot = effective_snapshot_for_document(
        store.load_document("meeting"), session.session_dir
    ).to_dict()
    published_sys_line = next(
        line
        for line in published_snapshot["effective_transcript"]
        if line["entry_id"] == sys_id
    )
    assert published_sys_line["speaker"] == "Dave"
    assert published_sys_line.get("speaker_auto") is not True

    append_op(
        session.session_dir,
        {"op": "undo", "target_op_id": assigned["op_id"]},
        entries=speaker_entries(entries),
    )
    ops, _ = read_ops(session.session_dir)
    restored = session_fold(session.session_dir, ops, speaker_entries(entries))
    assert restored.assignments[sys_id] == member_id
    assert sys_id not in restored.human_entries

    # The generic source placeholder is not a configured assignment target.
    with pytest.raises(ValueError, match="roster member"):
        from scarecrow.live_speaker_roster import check_admission

        check_admission(
            {
                "op": "assign",
                "entry_id": sys_id,
                "speaker_id": "ls:sys",
                "scope": "turn",
            },
            restored,
            ops,
        )


def test_effective_snapshot_and_export_derive_default_without_publishing_an_override(
    tmp_path,
):
    session = _session(tmp_path)
    entries = _append_turns(session)
    mic_id, sys_id = entries[0].entry_id, entries[1].entry_id
    session.finalize()
    session.release_active_marker()
    store = RecordingDocumentStore(tmp_path)
    doc = store.load_document("meeting")
    before_revision = doc.revision

    assert (
        publish_live_speakers(store, "meeting", session_dir=session.session_dir) is None
    )
    unchanged = store.load_document("meeting")
    assert unchanged.revision == before_revision
    assert unchanged.entry_voice_overrides == {}

    snapshot = effective_snapshot_for_document(unchanged, session.session_dir).to_dict()
    mic_line = next(
        line for line in snapshot["effective_transcript"] if line["entry_id"] == mic_id
    )
    sys_line = next(
        line for line in snapshot["effective_transcript"] if line["entry_id"] == sys_id
    )
    assert mic_line["speaker"] == "Dave"
    assert mic_line["speaker_auto"] is True
    assert sys_line.get("speaker") is None

    restarted = RecordingDocumentStore(tmp_path).load_document("meeting")
    frozen_export_snapshot = effective_snapshot_for_document(
        restarted, session.session_dir
    )
    reopened = frozen_export_snapshot.to_dict()
    assert (
        next(
            line
            for line in reopened["effective_transcript"]
            if line["entry_id"] == mic_id
        )["speaker"]
        == "Dave"
    )
    exported = render_export(
        frozen_export_snapshot,
        ExportOptions(
            format="json",
            speakers=True,
            timestamps=True,
            summary=True,
            notes=True,
            tasks=True,
            participants=True,
        ),
    )
    public = json.loads(exported.content)
    assert (
        next(line for line in public["transcript"] if line["text"] == "Mic words")[
            "speaker"
        ]
        == "Dave"
    )

    summary = summary_events(
        session.transcript_path.read_bytes(),
        project_recording_document(restarted),
        session.session_dir,
    )
    summary_mic = next(event for event in summary if event.get("text") == "Mic words")
    assert summary_mic["speaker"] == "Dave"
    assert summary_mic["speaker_auto"] is True


def test_human_label_on_configured_identity_is_not_auto_in_snapshot(tmp_path):
    session = _session(tmp_path)
    entries = _append_turns(session)
    mic_id = entries[0].entry_id
    append_op(
        session.session_dir,
        {"op": "label", "speaker_id": "ls:mic", "name": "Other"},
        entries=speaker_entries(entries),
    )
    session.finalize()
    session.release_active_marker()

    doc = RecordingDocumentStore(tmp_path).load_document("meeting")
    snapshot = effective_snapshot_for_document(doc, session.session_dir).to_dict()
    mic_line = next(
        line for line in snapshot["effective_transcript"] if line["entry_id"] == mic_id
    )
    assert mic_line["speaker"] == "Other"
    assert mic_line.get("speaker_auto") is not True


def test_human_assignment_to_configured_identity_overrides_auto_mapping(tmp_path):
    session = _session(tmp_path)
    entries = _append_turns(session)
    mic_id = entries[0].entry_id
    append_op(
        session.session_dir,
        {
            "op": "assign",
            "entry_id": mic_id,
            "speaker_id": "ls:mic",
            "scope": "turn",
        },
        entries=speaker_entries(entries),
    )
    session.finalize()
    session.release_active_marker()

    doc = RecordingDocumentStore(tmp_path).load_document("meeting")
    doc.entry_voice_overrides[mic_id] = {
        "name": "Prior automatic name",
        "provenance": "live_detect",
    }
    snapshot = effective_snapshot_for_document(doc, session.session_dir).to_dict()
    mic_line = next(
        line for line in snapshot["effective_transcript"] if line["entry_id"] == mic_id
    )
    assert mic_line["speaker"] == "Dave"
    assert mic_line.get("speaker_auto") is not True


@pytest.mark.parametrize(
    ("mapped_name", "expected_name"),
    [
        ("Speaker 1", "Dave"),
        ("Mic speaker", "Dave"),
        ("Bea", "Bea"),
        ("Speaker Johnson", "Speaker Johnson"),
    ],
)
def test_generic_auto_names_yield_to_configured_identity_in_snapshot_and_summary(
    tmp_path, mapped_name, expected_name
):
    session = _session(tmp_path)
    entries = _append_turns(session)
    mic_id = entries[0].entry_id
    session.finalize()
    session.release_active_marker()

    doc = RecordingDocumentStore(tmp_path).load_document("meeting")
    doc.entry_voice_overrides[mic_id] = {
        "name": mapped_name,
        "provenance": "live_detect",
    }
    effective = effective_snapshot_for_document(doc, session.session_dir).to_dict()
    mic_line = next(
        line for line in effective["effective_transcript"] if line["entry_id"] == mic_id
    )
    assert mic_line["speaker"] == expected_name
    assert mic_line["speaker_auto"] is True

    summary = summary_events(
        session.transcript_path.read_bytes(),
        project_recording_document(doc),
        session.session_dir,
    )
    summary_mic = next(event for event in summary if event.get("text") == "Mic words")
    assert summary_mic["speaker"] == expected_name
    assert summary_mic["speaker_auto"] is True


def test_provisional_and_unnamed_detection_keep_configured_identity():
    entries = [("mic-line", "mic")]
    provisional = {
        "op": "detect",
        "entry_id": "mic-line",
        "speaker_id": "ls:7",
        "provisional": True,
    }
    unnamed = {"op": "detect", "entry_id": "mic-line", "speaker_id": "ls:8"}

    for detected in (provisional, unnamed):
        state = fold([detected], entries, source_default_names={"mic": "Dave"})
        assert state.assignments["mic-line"] == "ls:mic"
        assert state.speakers["ls:mic"]["name"] == "Dave"
        assert state.speakers["ls:mic"]["configured"] is True

    promoted = fold(
        [
            provisional,
            {
                "op": "detect",
                "entry_id": "mic-line",
                "speaker_id": "ls:7",
                "name": "Jordan",
                "promotion": True,
            },
        ],
        entries,
        source_default_names={"mic": "Dave"},
    )
    assert promoted.assignments["mic-line"] == "ls:7"
    assert promoted.speakers["ls:7"]["name"] == "Jordan"


def test_named_detection_and_human_assignment_override_configured_fallback():
    entries = [("mic-line", "mic")]
    detected = {
        "op": "detect",
        "entry_id": "mic-line",
        "speaker_id": "ls:7",
        "name": "Jordan",
    }
    state = fold([detected], entries, source_default_names={"mic": "Dave"})
    assert state.assignments["mic-line"] == "ls:7"
    assert state.speakers["ls:7"]["name"] == "Jordan"
    assert state.speakers["ls:7"].get("configured") is not True

    human = {
        "op": "assign",
        "entry_id": "mic-line",
        "speaker_id": "ls:9",
        "scope": "turn",
    }
    unnamed = {"op": "detect", "entry_id": "mic-line", "speaker_id": "ls:10"}
    corrected = fold([human, unnamed], entries, source_default_names={"mic": "Dave"})
    assert corrected.assignments["mic-line"] == "ls:9"
    assert "mic-line" in corrected.human_entries

    # A later unnamed match may use a name already established for that voice.
    repeated = fold(
        [
            {
                "op": "detect",
                "entry_id": "first",
                "speaker_id": "ls:7",
                "name": "Jordan",
            },
            {"op": "detect", "entry_id": "second", "speaker_id": "ls:7"},
        ],
        [("first", "mic"), ("second", "mic")],
        source_default_names={"mic": "Dave"},
    )
    assert repeated.assignments["second"] == "ls:7"
